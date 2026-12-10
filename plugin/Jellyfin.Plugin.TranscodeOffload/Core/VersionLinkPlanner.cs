using System;
using System.Collections.Generic;
using System.Linq;

namespace Jellyfin.Plugin.TranscodeOffload.Core;

public sealed class LinkFacts
{
    public bool SourceFound { get; init; }
    public bool OutputFound { get; init; }
    public bool SameItem { get; init; }
    /// <summary>原片条目的版本列表（GetAllVersions）里已经有成品路径。</summary>
    public bool OutputListedBySource { get; init; }
    /// <summary>原片已经是别的条目（不是成品）的备用版本。</summary>
    public bool SourceIsAlternateOfOther { get; init; }
    /// <summary>成品已经是别的条目（不是原片）的备用版本。</summary>
    public bool OutputIsAlternateOfOther { get; init; }
    public bool PreferOutputPrimary { get; init; }
}

/// <summary>
/// 在 Jellyfin 进程内把成品挂成同条目的版本（数据库链接，和后台「合并版本」一样，不依赖文件名）。
/// 默认播放的是条目自己的那个文件（12.4 的 GetMediaSources 把自己排第一），所以「默认播放成品」= 让成品当主版本。
/// Jellyfin 已经按文件名自己归了组时不再加链接（否则版本列表里同一个文件出现两次）。
/// </summary>
public static class VersionLinkPlanner
{
    public static LinkDecision Decide(LinkFacts f)
    {
        if (!f.SourceFound)
        {
            return LinkDecision.SourceMissing;
        }

        if (f.SameItem || f.OutputListedBySource)
        {
            return LinkDecision.AlreadyGrouped;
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
