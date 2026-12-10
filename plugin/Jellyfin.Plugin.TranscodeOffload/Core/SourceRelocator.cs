using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;

namespace Jellyfin.Plugin.TranscodeOffload.Core;

/// <summary>原片所在目录里的一个候选文件。</summary>
public sealed class SourceCandidate
{
    public string Path { get; init; } = string.Empty;

    public long SizeBytes { get; init; }
}

/// <summary>
/// 原片被改名（比如为了让 Jellyfin 默认播成品，人工给原片加上规格后缀）后，台账按旧路径找不到它：
/// 在原来的目录里按文件大小找回来。纯函数，单测覆盖。
/// 只在同一目录里找、只认大小完全一样的视频、排除我们的成品和台账里别的条目用着的文件；
/// 恰好一个才算找到，多个算「认不出」（不猜），一个都没有就当原片不在了。
/// </summary>
public static class SourceRelocator
{
    public const string Found = "found";
    public const string None = "none";
    public const string Ambiguous = "ambiguous";

    private static readonly HashSet<string> VideoExtensions = new(StringComparer.OrdinalIgnoreCase)
    {
        ".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts", ".m2ts", ".mts", ".wmv", ".webm", ".iso", ".mpg", ".mpeg", ".flv", ".rmvb",
    };

    public static bool IsVideo(string path) => VideoExtensions.Contains(System.IO.Path.GetExtension(path));

    /// <param name="entry">台账条目（用它的旧路径、原片大小、成品路径）。</param>
    /// <param name="candidates">旧路径所在目录里现在的文件。</param>
    /// <param name="taken">台账里其他条目正用着的原片 / 成品路径。</param>
    public static (string Status, string? Path) Pick(LedgerEntry entry, IEnumerable<SourceCandidate> candidates, ISet<string> taken)
    {
        if (entry.SourceSize is not long size || size <= 0)
        {
            return (None, null);
        }

        var dir = System.IO.Path.GetDirectoryName(entry.SourcePath);
        var output = entry.OutputPath ?? entry.ExpectedOutputPath;
        var matches = candidates
            .Where(c => c.SizeBytes == size
                && IsVideo(c.Path)
                && string.Equals(System.IO.Path.GetDirectoryName(c.Path), dir, StringComparison.Ordinal)
                && !string.Equals(c.Path, entry.SourcePath, StringComparison.Ordinal)
                && !string.Equals(c.Path, output, StringComparison.Ordinal)
                && !TargetPlanner.IsOutputName(System.IO.Path.GetFileNameWithoutExtension(c.Path))
                && !taken.Contains(c.Path))
            .Select(c => c.Path)
            .Distinct(StringComparer.Ordinal)
            .ToList();

        return matches.Count switch
        {
            0 => (None, null),
            1 => (Found, matches[0]),
            _ => (Ambiguous, null),
        };
    }
}
