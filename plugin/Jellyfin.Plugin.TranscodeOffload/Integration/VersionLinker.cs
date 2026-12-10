using System;
using System.Linq;
using System.Threading;
using System.Threading.Tasks;
using Jellyfin.Plugin.TranscodeOffload.Core;
using MediaBrowser.Controller.Entities;
using MediaBrowser.Controller.Library;
using MediaBrowser.Controller.Providers;
using MediaBrowser.Model.IO;
using Microsoft.Extensions.Logging;

namespace Jellyfin.Plugin.TranscodeOffload.Integration;

/// <summary>
/// 进程内把成品挂成原片同条目的版本：和 12.4 的 /Videos/MergeVersions 同样的数据库链接（SetPrimaryVersionId +
/// LinkedAlternateVersions + RerouteLinkedChildReferencesAsync），但不需要 API key 和管理员身份，主版本由我们指定。
/// 调用方（OffloadEngine）保证同一时间只做一个链接。
/// </summary>
public sealed class VersionLinker
{
    private readonly ILibraryManager _library;
    private readonly IProviderManager _providers;
    private readonly IFileSystem _fileSystem;
    private readonly ILogger<VersionLinker> _logger;

    public VersionLinker(ILibraryManager library, IProviderManager providers, IFileSystem fileSystem, ILogger<VersionLinker> logger)
    {
        _library = library;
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
        return new LinkFacts
        {
            SourceFound = src is not null,
            OutputFound = outp is not null,
            SameItem = src is not null && outp is not null && src.Id.Equals(outp.Id),
            OutputListedBySource = listed,
            SourceIsAlternateOfOther = src?.PrimaryVersionId is Guid p && (outp is null || !p.Equals(outp.Id)),
            OutputIsAlternateOfOther = outp?.PrimaryVersionId is Guid q && (src is null || !q.Equals(src.Id)),
            PreferOutputPrimary = preferOutputPrimary,
        };
    }

    public async Task<LinkDecision> TryLinkAsync(string sourcePath, string outputPath, bool preferOutputPrimary, CancellationToken ct)
    {
        var facts = Inspect(sourcePath, outputPath, preferOutputPrimary, out var source, out var output);
        var decision = VersionLinkPlanner.Decide(facts);
        if (decision != LinkDecision.LinkOutputPrimary && decision != LinkDecision.LinkSourcePrimary)
        {
            return decision;
        }

        // FindByPath 给的是新建的副本；按 id 取缓存里共享的那个实例再改
        var src = _library.GetItemById(source!.Id) as Video ?? source;
        var outp = _library.GetItemById(output!.Id) as Video ?? output;
        if (decision == LinkDecision.LinkOutputPrimary)
        {
            CopyProviderIds(src, outp);
            await MergeAsync(outp, src, ct).ConfigureAwait(false);
            // 成品当主版本后，条目的元数据按成品重新刷新一次（已带上原片的 TMDB 等 id）
            _providers.QueueRefresh(
                outp.Id,
                new MetadataRefreshOptions(new DirectoryService(_fileSystem)) { MetadataRefreshMode = MetadataRefreshMode.Default },
                RefreshPriority.Normal);
        }
        else
        {
            await MergeAsync(src, outp, ct).ConfigureAwait(false);
        }

        _logger.LogInformation("已把 {Output} 和 {Source} 挂成同一条目（{Mode}）", outputPath, sourcePath, decision);
        return decision;
    }

    private async Task MergeAsync(Video primary, Video alternate, CancellationToken ct)
    {
        var ids = VersionLinkPlanner.MergeLinkIds(
            primary.Id,
            primary.LinkedAlternateVersions.Select(l => l.ItemId),
            alternate.Id,
            alternate.LinkedAlternateVersions.Select(l => l.ItemId));

        // 备用版本原来带着的链接转给新主版本
        foreach (var id in alternate.LinkedAlternateVersions.Select(l => l.ItemId).OfType<Guid>())
        {
            if (!id.Equals(primary.Id) && _library.GetItemById(id) is Video moved)
            {
                moved.SetPrimaryVersionId(primary.Id);
                await moved.UpdateToRepositoryAsync(ItemUpdateType.MetadataEdit, ct).ConfigureAwait(false);
            }
        }

        alternate.SetPrimaryVersionId(primary.Id);
        alternate.LinkedAlternateVersions = Array.Empty<LinkedChild>();
        await alternate.UpdateToRepositoryAsync(ItemUpdateType.MetadataEdit, ct).ConfigureAwait(false);
        await _library.RerouteLinkedChildReferencesAsync(alternate.Id, primary.Id).ConfigureAwait(false);

        primary.SetPrimaryVersionId(null);
        primary.LinkedAlternateVersions = ids
            .Select(id => new LinkedChild { ItemId = id, Type = LinkedChildType.LinkedAlternateVersion })
            .ToArray();
        await primary.UpdateToRepositoryAsync(ItemUpdateType.MetadataEdit, ct).ConfigureAwait(false);
    }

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
