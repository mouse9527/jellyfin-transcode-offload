using System;
using System.Collections.Generic;
using System.Linq;

namespace Jellyfin.Plugin.TranscodeOffload.Core;

/// <summary>Jellyfin 里的一个视频条目，只带判断版本组要用的字段。</summary>
public sealed class VersionNode
{
    public Guid Id { get; init; }

    public string Path { get; init; } = string.Empty;

    /// <summary>不为空 = 这个条目是别的条目（主版本）的备用版本。</summary>
    public Guid? PrimaryVersionId { get; init; }
}

/// <summary>
/// 插件看 Jellyfin 库的窗口（生产实现是 <c>LibraryVersionCatalog</c>，测试用假的）。
/// 按路径找条目时必须能找到被降为备用版本、或者归别的条目所有的条目：12.4 的 <c>FindByPath</c> 会把它们滤掉（M-831）。
/// </summary>
public interface IVersionCatalog
{
    /// <summary>
    /// 按文件路径找视频条目，包括备用版本和归别的条目所有的条目。同一路径有多条时优先 <paramref name="preferId"/>，否则取最新的。
    /// 空白路径返回 null，不查库（12.4 的 Path 条件为空白时会被省略，等于查全库）。
    /// </summary>
    VersionNode? FindByPath(string path, Guid? preferId);

    VersionNode? FindById(Guid id);

    /// <summary>条目所在版本组全部文件的路径（Jellyfin 的 <c>GetAllVersions()</c>，含条目自己）。</summary>
    IReadOnlyList<string> VersionPaths(Guid id);

    bool FileExists(string path);
}

/// <summary>
/// 看原片和成品在 Jellyfin 里的现状，给出 <see cref="LinkFacts"/>。跟踪（挂版本）和对账用同一套判断（M-831）。
/// 「已经在同一组」看版本组主版本的 <c>GetAllVersions()</c>：原片是主版本时主版本就是它自己，原片被降为备用版本
/// （插件挂成品当主版本，或者 Jellyfin 按文件名让成品当主版本）时主版本是它指向的那个条目。
/// </summary>
public static class LinkInspector
{
    public static LinkFacts Inspect(
        IVersionCatalog catalog,
        string sourcePath,
        string? sourceItemId,
        string outputPath,
        bool preferOutputPrimary,
        out VersionNode? source,
        out VersionNode? output)
    {
        Guid? hint = Guid.TryParse(sourceItemId, out var parsed) && parsed != Guid.Empty ? parsed : null;
        // 空白路径一律不查库：12.4 的 Path 条件为空白时整条省略，会查出全库任意条目（审查 R1）
        source = Blank(sourcePath) ? null : catalog.FindByPath(sourcePath, hint);
        if (source is null && !Blank(sourcePath) && hint is Guid id && catalog.FindById(id) is { } byId && SamePath(byId.Path, sourcePath))
        {
            // 台账里记的原片条目 id：只在它还指向同一个文件时用（文件被移动、改名后 Jellyfin 会建新条目，旧 id 不算）
            source = byId;
        }

        output = Blank(outputPath) ? null : catalog.FindByPath(outputPath, null);
        var src = source;
        var outp = output;

        // 版本组主版本：原片是备用版本时是它指向的那个条目，否则是原片自己
        var head = src;
        if (src?.PrimaryVersionId is Guid headId && catalog.FindById(headId) is { } primaryOfGroup)
        {
            head = primaryOfGroup;
        }

        var groupPaths = head is null ? Array.Empty<string>() : catalog.VersionPaths(head.Id);
        var grouped = !Blank(sourcePath) && !Blank(outputPath) && groupPaths.Any(p => SamePath(p, outputPath)) && groupPaths.Any(p => SamePath(p, sourcePath));

        return new LinkFacts
        {
            SourceFound = src is not null,
            SourceFileExists = src is not null || (!Blank(sourcePath) && catalog.FileExists(sourcePath)),
            OutputFound = outp is not null,
            SameItem = src is not null && outp is not null && src.Id.Equals(outp.Id),
            OutputListedBySource = grouped,
            SourceIsAlternateOfOther = src?.PrimaryVersionId is Guid p && (outp is null || !p.Equals(outp.Id)),
            OutputIsAlternateOfOther = outp?.PrimaryVersionId is Guid q && (src is null || !q.Equals(src.Id)),
            PreferOutputPrimary = preferOutputPrimary,
            // 默认播放 = 版本组主版本自己的文件（12.4 GetMediaSources 把条目自己排第一；库里显示、被点播放的是主版本）
            DefaultIsOutput = head is not null && !Blank(outputPath) && SamePath(head.Path, outputPath),
        };
    }

    private static bool SamePath(string? a, string? b) => string.Equals(a, b, StringComparison.Ordinal);

    /// <summary>空白路径（台账缺成品路径等）：当成没找到，不查库、不算同组。</summary>
    public static bool Blank(string? path) => string.IsNullOrWhiteSpace(path);
}
