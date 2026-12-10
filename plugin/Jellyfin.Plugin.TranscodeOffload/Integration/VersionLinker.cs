using System;
using System.Collections.Generic;
using System.Linq;
using System.Threading;
using System.Threading.Tasks;
using Jellyfin.Plugin.TranscodeOffload.Core;
using MediaBrowser.Controller.Entities;
using MediaBrowser.Controller.Library;
using MediaBrowser.Controller.Persistence;
using MediaBrowser.Controller.Providers;
using MediaBrowser.Model.IO;
using Microsoft.Extensions.Logging;

namespace Jellyfin.Plugin.TranscodeOffload.Integration;

/// <summary>
/// 进程内把成品挂成原片同条目的版本：和 12.4 的 /Videos/MergeVersions 同样的数据库链接（SetPrimaryVersionId +
/// LinkedAlternateVersions + 把播放列表 / 合集里对被藏版本的引用改到主版本），但不需要 API key 和管理员身份，主版本由我们指定。
/// 引用改写不用 RerouteLinkedChildReferencesAsync（它一次改完、不告诉改了哪些位置）：先把要改的父条目和位置记进日志落盘，再逐个改。
/// 调用方（OffloadEngine）保证同一时间只做一个链接。
///
/// 可恢复：动数据库前先把两边原来的样子记进链接日志（<see cref="LinkJournal"/>，存在台账里），每做完一步落一次盘。
/// 写入顺序保证任何一步中断都不会把条目藏起来：先让主版本列出备用版本，再让备用版本指向主版本
/// （反过来的话，中断时备用版本被藏起来、主版本又不列它，库里就看不到了）。中断的链接由 <see cref="RollbackAsync"/> 撤回原样。
/// </summary>
public sealed class VersionLinker
{
    private readonly ILibraryManager _library;
    private readonly ILinkedChildrenService _linkedChildren;
    private readonly IProviderManager _providers;
    private readonly IFileSystem _fileSystem;
    private readonly ILogger<VersionLinker> _logger;

    public VersionLinker(ILibraryManager library, ILinkedChildrenService linkedChildren, IProviderManager providers, IFileSystem fileSystem, ILogger<VersionLinker> logger)
    {
        _library = library;
        _linkedChildren = linkedChildren;
        _providers = providers;
        _fileSystem = fileSystem;
        _logger = logger;
    }

    public LinkFacts Inspect(string sourcePath, string outputPath, bool preferOutputPrimary, out Video? source, out Video? output)
    {
        source = _library.FindByPath(sourcePath, false) as Video;
        output = _library.FindByPath(outputPath, false) as Video;
        var src = source;
        var outp = output;
        var listed = src is not null && src.GetAllVersions().Any(v => string.Equals(v.Path, outputPath, StringComparison.Ordinal));

        // 默认播放 = 版本组主版本自己的文件（12.4 GetMediaSources 把条目自己排第一；库里显示、被点播放的是主版本）
        var head = src;
        if (src?.PrimaryVersionId is Guid headId && _library.GetItemById(headId) is Video primaryOfGroup)
        {
            head = primaryOfGroup;
        }

        return new LinkFacts
        {
            SourceFound = src is not null,
            SourceFileExists = src is not null || System.IO.File.Exists(sourcePath),
            OutputFound = outp is not null,
            SameItem = src is not null && outp is not null && src.Id.Equals(outp.Id),
            OutputListedBySource = listed,
            SourceIsAlternateOfOther = src?.PrimaryVersionId is Guid p && (outp is null || !p.Equals(outp.Id)),
            OutputIsAlternateOfOther = outp?.PrimaryVersionId is Guid q && (src is null || !q.Equals(src.Id)),
            PreferOutputPrimary = preferOutputPrimary,
            DefaultIsOutput = head is not null && string.Equals(head.Path, outputPath, StringComparison.Ordinal),
            DefaultIsSourceNamedAsFolder = head is not null && src is not null
                && string.Equals(head.Path, src.Path, StringComparison.Ordinal)
                && IsNamedAsFolder(src.Path),
        };
    }

    /// <summary>文件名（不含扩展名）和所在文件夹名完全相同（12.4 VideoListResolver 选主版本用的就是这个 Ordinal 比较）。</summary>
    private static bool IsNamedAsFolder(string? path)
    {
        if (string.IsNullOrEmpty(path))
        {
            return false;
        }

        var folder = System.IO.Path.GetFileName(System.IO.Path.GetDirectoryName(path));
        return !string.IsNullOrEmpty(folder)
            && string.Equals(System.IO.Path.GetFileNameWithoutExtension(path), folder, StringComparison.Ordinal);
    }

    /// <summary>判断并（需要时）链接。entry.Link 记链接日志，save 把台账落盘（每一步之后调用）。</summary>
    public async Task<LinkDecision> TryLinkAsync(LedgerEntry entry, bool preferOutputPrimary, Action save, CancellationToken ct)
    {
        var outputPath = entry.OutputPath ?? entry.ExpectedOutputPath;
        var facts = Inspect(entry.SourcePath, outputPath, preferOutputPrimary, out var source, out var output);
        var decision = VersionLinkPlanner.Decide(facts);
        if (decision != LinkDecision.LinkOutputPrimary && decision != LinkDecision.LinkSourcePrimary)
        {
            return decision;
        }

        // FindByPath 给的是新建的副本；按 id 取缓存里共享的那个实例再改
        var src = _library.GetItemById(source!.Id) as Video ?? source;
        var outp = _library.GetItemById(output!.Id) as Video ?? output;
        var outputPrimary = decision == LinkDecision.LinkOutputPrimary;
        var primary = outputPrimary ? outp : src;
        var alternate = outputPrimary ? src : outp;

        var now = DateTime.UtcNow;
        var journal = new LinkJournal
        {
            Mode = outputPrimary ? "output_primary" : "source_primary",
            PrimaryId = primary.Id,
            PrimaryPath = primary.Path,
            AlternateId = alternate.Id,
            AlternatePath = alternate.Path,
            PrimaryPrevLinks = LinkIds(primary),
            PrimaryPrevPrimaryId = primary.PrimaryVersionId,
            AlternatePrevLinks = LinkIds(alternate),
            AlternatePrevPrimaryId = alternate.PrimaryVersionId,
            StartedUtc = now,
            UpdatedUtc = now,
        };
        entry.Link = journal;
        save();

        if (outputPrimary)
        {
            CopyProviderIds(src, outp);
        }

        await MergeAsync(primary, alternate, journal, save, ct).ConfigureAwait(false);

        if (outputPrimary)
        {
            // 成品当主版本后，条目的元数据按成品重新刷新一次（已带上原片的 TMDB 等 id）
            _providers.QueueRefresh(
                outp.Id,
                new MetadataRefreshOptions(new DirectoryService(_fileSystem)) { MetadataRefreshMode = MetadataRefreshMode.Default },
                RefreshPriority.Normal);
        }

        Mark(journal, LinkJournal.Done, save);
        _logger.LogInformation("已把 {Output} 和 {Source} 挂成同一条目（{Mode}）", outputPath, entry.SourcePath, decision);
        return decision;
    }

    /// <summary>
    /// 把链接撤回到日志里记的原样（中途失败或停用插件前用）。幂等：每一步都直接写成「原来的值」，做到哪一步中断都能重跑。
    /// </summary>
    public async Task RollbackAsync(LinkJournal j, Action save, CancellationToken ct)
    {
        var primary = _library.GetItemById(j.PrimaryId) as Video;
        var alternate = _library.GetItemById(j.AlternateId) as Video;

        // 只还原日志里记下的父条目，而且只在现状和我们改完时记下的样子逐项一致时还原（能确认改的就是那几条）；
        // 之后被人动过的列表不碰，记为需人工核对（核对接口报 needs_manual_check）。成品上别的引用一律不动
        if (alternate is not null)
        {
            foreach (var c in j.Refs)
            {
                if (ParentOf(c.ParentId) is not { } parent)
                {
                    c.NeedsManualCheck = true;
                    _logger.LogWarning("撤销链接时找不到播放列表 / 合集 {Name}（{Id}），需人工核对", c.ParentName, c.ParentId);
                    continue;
                }

                var (outcome, restored) = RefEdits.Restore(parent.LinkedChildren, ManualId, WithId, NewManual, c, j.AlternateId, parent.DateLastSaved);
                c.NeedsManualCheck = outcome == RefRestore.NeedsManualCheck;
                if (outcome == RefRestore.Restored && restored is not null)
                {
                    parent.LinkedChildren = restored.ToArray();
                    await parent.UpdateToRepositoryAsync(ItemUpdateType.MetadataEdit, ct).ConfigureAwait(false);
                }
                else if (c.NeedsManualCheck)
                {
                    _logger.LogWarning("播放列表 / 合集 {Name} 在链接后被改动过，认不出插件改的引用，保留现状、需人工核对", c.ParentName);
                }

                save();
            }
        }

        if (alternate is not null)
        {
            alternate.SetPrimaryVersionId(j.AlternatePrevPrimaryId);
            alternate.LinkedAlternateVersions = ToLinks(j.AlternatePrevLinks);
            await alternate.UpdateToRepositoryAsync(ItemUpdateType.MetadataEdit, ct).ConfigureAwait(false);
        }

        // 备用版本原来带着的链接：链接时转给了新主版本，还回去
        foreach (var id in j.AlternatePrevLinks)
        {
            if (_library.GetItemById(id) is Video moved)
            {
                moved.SetPrimaryVersionId(j.AlternateId);
                await moved.UpdateToRepositoryAsync(ItemUpdateType.MetadataEdit, ct).ConfigureAwait(false);
            }
        }

        if (primary is not null)
        {
            primary.SetPrimaryVersionId(j.PrimaryPrevPrimaryId);
            primary.LinkedAlternateVersions = ToLinks(j.PrimaryPrevLinks);
            await primary.UpdateToRepositoryAsync(ItemUpdateType.MetadataEdit, ct).ConfigureAwait(false);
        }

        Mark(j, LinkJournal.RolledBack, save);
        _logger.LogInformation("已撤销 {Alternate} → {Primary} 的版本链接", j.AlternatePath, j.PrimaryPath);
    }

    /// <summary>按日志核对两边条目的现状。</summary>
    public (string Status, List<string> Problems) Audit(LinkJournal j)
    {
        var parents = new Dictionary<Guid, IReadOnlyList<Guid?>?>();
        foreach (var c in j.Refs)
        {
            parents[c.ParentId] = ParentOf(c.ParentId)?.LinkedChildren.Select(ManualId).ToList();
        }

        return LinkAudit.Check(j, StateOf(j.PrimaryId), StateOf(j.AlternateId), parents);
    }

    /// <summary>父条目（播放列表 / 合集），只认已经从数据库读全了子项的实例：没读全时它的空列表意思是「不知道」，写回去会清空它。</summary>
    private Folder? ParentOf(Guid id)
        => _library.GetItemById(id) is Folder { LinkedChildrenLoaded: true } f ? f : null;

    private static Guid? ManualId(LinkedChild lc)
        => lc.Type == LinkedChildType.Manual ? lc.ItemId : null;

    private static LinkedChild WithId(LinkedChild lc, Guid id)
        => new() { ItemId = id, Type = lc.Type };

    private static LinkedChild NewManual(Guid id)
        => new() { ItemId = id, Type = LinkedChildType.Manual };

    private VersionState StateOf(Guid id)
        => _library.GetItemById(id) is Video v
            ? new VersionState { Exists = true, PrimaryVersionId = v.PrimaryVersionId, LinkedIds = LinkIds(v) }
            : new VersionState { Exists = false };

    private async Task MergeAsync(Video primary, Video alternate, LinkJournal j, Action save, CancellationToken ct)
    {
        var ids = VersionLinkPlanner.MergeLinkIds(primary.Id, j.PrimaryPrevLinks.Select(g => (Guid?)g), alternate.Id, j.AlternatePrevLinks.Select(g => (Guid?)g));

        // 1. 主版本先列出所有版本（此时备用版本还独立显示：中断最多是「多显示一个」，不会藏掉任何条目）
        primary.SetPrimaryVersionId(null);
        primary.LinkedAlternateVersions = ToLinks(ids);
        await primary.UpdateToRepositoryAsync(ItemUpdateType.MetadataEdit, ct).ConfigureAwait(false);
        Mark(j, LinkJournal.PrimarySaved, save);

        // 2. 备用版本原来带着的链接转给新主版本（主版本已经列着它们）
        foreach (var id in j.AlternatePrevLinks)
        {
            if (!id.Equals(primary.Id) && _library.GetItemById(id) is Video moved)
            {
                moved.SetPrimaryVersionId(primary.Id);
                await moved.UpdateToRepositoryAsync(ItemUpdateType.MetadataEdit, ct).ConfigureAwait(false);
            }
        }

        Mark(j, LinkJournal.Moved, save);

        // 3. 备用版本指向主版本（从库里隐藏）
        alternate.SetPrimaryVersionId(primary.Id);
        alternate.LinkedAlternateVersions = Array.Empty<LinkedChild>();
        await alternate.UpdateToRepositoryAsync(ItemUpdateType.MetadataEdit, ct).ConfigureAwait(false);
        Mark(j, LinkJournal.AlternateSaved, save);

        // 4. 播放列表 / 合集里对备用版本的引用改到主版本：每个父条目先把改前、改后的完整样子记进日志落盘，再改，改完再记一次
        Mark(j, LinkJournal.RefsPlanned, save);
        foreach (var parentId in _linkedChildren.GetManualLinkedParentIds(alternate.Id))
        {
            if (_library.GetItemById(parentId) is not Folder)
            {
                _logger.LogWarning("引用 {Alternate} 的 {Parent} 不是播放列表 / 合集，跳过", alternate.Path, parentId);
                continue;
            }

            var parent = ParentOf(parentId)
                ?? throw new InvalidOperationException("播放列表 / 合集 " + parentId.ToString("N") + " 读不全子项，不改引用");
            var snapshot = parent.LinkedChildren;
            if (RefEdits.Plan(parent.Id, parent.Name ?? string.Empty, snapshot, ManualId, alternate.Id, primary.Id) is not { } c)
            {
                continue;
            }

            j.Refs.Add(c);
            Mark(j, LinkJournal.RefsPlanned, save); // 先落日志

            parent.LinkedChildren = RefEdits.Forward(snapshot, ManualId, WithId, c, alternate.Id, primary.Id).ToArray();
            await parent.UpdateToRepositoryAsync(ItemUpdateType.MetadataEdit, ct).ConfigureAwait(false);
            c.AfterSavedUtc = parent.DateLastSaved; // 保存时刷新的修订时间：撤销时用它确认没人再动过这个列表
            c.Applied = true;
            Mark(j, LinkJournal.RefsPlanned, save);
        }

        Mark(j, LinkJournal.Rerouted, save);
    }

    private static void Mark(LinkJournal j, string step, Action save)
    {
        j.Step = step;
        j.UpdatedUtc = DateTime.UtcNow;
        save();
    }

    private static List<Guid> LinkIds(Video v)
        => v.LinkedAlternateVersions.Select(l => l.ItemId).OfType<Guid>().Where(g => g != Guid.Empty).ToList();

    private static LinkedChild[] ToLinks(IEnumerable<Guid> ids)
        => ids.Select(id => new LinkedChild { ItemId = id, Type = LinkedChildType.LinkedAlternateVersion }).ToArray();

    private static void CopyProviderIds(BaseItem from, BaseItem to)
    {
        foreach (var kv in from.ProviderIds)
        {
            if (!to.ProviderIds.ContainsKey(kv.Key))
            {
                to.ProviderIds[kv.Key] = kv.Value;
            }
        }
    }
}
