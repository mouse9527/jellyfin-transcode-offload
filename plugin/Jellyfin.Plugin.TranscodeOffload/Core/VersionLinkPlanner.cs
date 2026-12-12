using System;
using System.Collections.Generic;
using System.Linq;

namespace Jellyfin.Plugin.TranscodeOffload.Core;

/// <summary>版本组里的一个条目，只取判断要用的字段（判断逻辑和单测不依赖 Jellyfin 的 Video）。</summary>
public sealed class VersionNode
{
    public Guid Id { get; init; }
    public string? Path { get; init; }
    /// <summary>不为空 = 这是别的条目的备用版本（12.4 里插件挂的和按文件名归组的都会设）。</summary>
    public Guid? PrimaryVersionId { get; init; }
}

public sealed class LinkFacts
{
    public bool SourceFound { get; init; }
    /// <summary>原片文件在磁盘上（Jellyfin 里还没有条目时用来区分「还没扫到、等扫库」和「原片没了」）。</summary>
    public bool SourceFileExists { get; init; }
    public bool OutputFound { get; init; }
    public bool SameItem { get; init; }
    /// <summary>
    /// 原片所在版本组里已经有成品：看组主版本（原片是备用版本时是它的主版本，否则是原片自己）的 GetAllVersions，
    /// 原片、成品谁当主版本都算（M-832）。
    /// </summary>
    public bool OutputListedBySource { get; init; }
    /// <summary>原片已经是别的条目（不是成品）的备用版本。</summary>
    public bool SourceIsAlternateOfOther { get; init; }
    /// <summary>成品已经是别的条目（不是原片）的备用版本。</summary>
    public bool OutputIsAlternateOfOther { get; init; }
    public bool PreferOutputPrimary { get; init; }
    /// <summary>
    /// 条目默认播放的就是成品：版本组的主版本（库里显示、点播放时 GetMediaSources 排第一的那个）的文件是成品。
    /// 只在已经同组时有意义。
    /// </summary>
    public bool DefaultIsOutput { get; init; }
}

/// <summary>
/// 在 Jellyfin 进程内把成品挂成同条目的版本（数据库链接，和后台「合并版本」一样，不依赖文件名）。
/// 默认播放的是条目自己的那个文件（12.4 的 GetMediaSources 把自己排第一），所以「默认播放成品」= 让成品当主版本。
/// Jellyfin 已经按文件名自己归了组时不再加链接（否则版本列表里同一个文件出现两次），但要确认默认播放的是成品：
/// 12.4 按文件名归组时，文件名和文件夹名完全相同的那个文件当主版本（VideoListResolver），常见的「原片名 = 文件夹名」
/// 就会让原片当主版本、默认播放原片；没有同名文件时带分辨率字样的文件按分辨率从高到低排第一（原片 2160p 也会压过成品 1080p）。
/// 12.4 没有给插件改这个顺序的接口（IMediaSourceProvider 只能追加动态源）。按 Owner 2026-12-10 的决定，按文件名归组后默认播的不是成品的
/// 片子（原片与文件夹同名、或不同名但排序在成品前面）都接受默认播原片：只标记 default_is_source 并在插件页列出，用户手动选成品版本，
/// 不改原片文件名、不改成品命名。按文件名归的组每次扫库都会重建，插件不去改它的主版本。
/// </summary>
public static class VersionLinkPlanner
{
    /// <summary>
    /// 按现状算链接事实（M-832）。
    /// <paramref name="source"/> / <paramref name="output"/> 是按路径查到的条目，必须连备用版本一起查（12.4 的 FindByPath 会把备用版本滤掉，
    /// 原片被降成备用版本后就「找不到原片」，见 VersionLinker.FindVideo）。
    /// <paramref name="head"/> 是原片所在版本组的主版本（原片自己是主版本时就是原片），<paramref name="group"/> 是它的 GetAllVersions。
    /// </summary>
    public static LinkFacts Facts(
        string outputPath,
        VersionNode? source,
        VersionNode? output,
        VersionNode? head,
        IReadOnlyCollection<VersionNode> group,
        bool sourceFileExists,
        bool preferOutputPrimary)
    {
        var listed = source is not null && group.Any(v =>
            string.Equals(v.Path, outputPath, StringComparison.Ordinal) || (output is not null && v.Id.Equals(output.Id)));

        return new LinkFacts
        {
            SourceFound = source is not null,
            SourceFileExists = source is not null || sourceFileExists,
            OutputFound = output is not null,
            SameItem = source is not null && output is not null && source.Id.Equals(output.Id),
            OutputListedBySource = listed,
            SourceIsAlternateOfOther = source?.PrimaryVersionId is Guid p && (output is null || !p.Equals(output.Id)),
            OutputIsAlternateOfOther = output?.PrimaryVersionId is Guid q && (source is null || !q.Equals(source.Id)),
            PreferOutputPrimary = preferOutputPrimary,
            DefaultIsOutput = head is not null && string.Equals(head.Path, outputPath, StringComparison.Ordinal),
        };
    }

    /// <summary>原片和成品已经在同一个版本组里（跟踪时判完成、对账时判「链接还在」用的是同一个口径）。</summary>
    public static bool IsGrouped(LinkFacts f) => f.SameItem || f.OutputListedBySource;

    public static LinkDecision Decide(LinkFacts f)
    {
        if (!f.SourceFound)
        {
            // 原片文件还在只是 Jellyfin 还没扫到：等，不判失败
            return f.SourceFileExists ? LinkDecision.Wait : LinkDecision.SourceMissing;
        }

        if (IsGrouped(f))
        {
            if (!f.PreferOutputPrimary || f.DefaultIsOutput)
            {
                return LinkDecision.AlreadyGrouped;
            }

            return LinkDecision.GroupedSourceDefault;
        }

        if (!f.OutputFound)
        {
            return LinkDecision.Wait;
        }

        if (f.SourceIsAlternateOfOther || f.OutputIsAlternateOfOther)
        {
            return LinkDecision.Conflict;
        }

        return f.PreferOutputPrimary ? LinkDecision.LinkOutputPrimary : LinkDecision.LinkSourcePrimary;
    }

    /// <summary>
    /// 新主版本的链接列表：主版本原有的链接 + 新的备用版本 + 备用版本原来带着的链接（转给新主版本），
    /// 去重、去掉主版本自己。没有 id 的旧链接（12 之前只有路径的）丢弃。
    /// </summary>
    public static List<Guid> MergeLinkIds(Guid primaryId, IEnumerable<Guid?> primaryLinked, Guid alternateId, IEnumerable<Guid?> alternateLinked)
    {
        var result = new List<Guid>();
        foreach (var id in primaryLinked.Concat(new Guid?[] { alternateId }).Concat(alternateLinked))
        {
            if (id is Guid g && g != Guid.Empty && g != primaryId && !result.Contains(g))
            {
                result.Add(g);
            }
        }

        return result;
    }
}
