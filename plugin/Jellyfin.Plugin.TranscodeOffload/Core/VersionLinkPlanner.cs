using System;
using System.Collections.Generic;
using System.Linq;

namespace Jellyfin.Plugin.TranscodeOffload.Core;

public sealed class LinkFacts
{
    public bool SourceFound { get; init; }
    /// <summary>原片文件在磁盘上（Jellyfin 里还没有条目时用来区分「还没扫到、等扫库」和「原片没了」）。</summary>
    public bool SourceFileExists { get; init; }
    public bool OutputFound { get; init; }
    public bool SameItem { get; init; }
    /// <summary>
    /// 原片和成品已经在同一个版本组：版本组主版本（原片自己，或原片被降为备用版本时它指向的那个条目）的
    /// GetAllVersions 里同时有原片和成品的路径（M-831：原片当备用版本时也算）。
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

    /// <summary>原片和成品已经是同一个条目的版本（跟踪挂版本、对账判「链接丢了」都用这一条，M-831）。</summary>
    public static bool IsGrouped(LinkFacts f) => f.SourceFound && (f.SameItem || f.OutputListedBySource);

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
