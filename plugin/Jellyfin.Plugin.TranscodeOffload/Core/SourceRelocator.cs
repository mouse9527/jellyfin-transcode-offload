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

    /// <summary>文件身份（设备号 + inode，见 Integration.FileIdentity），取不到为 null。</summary>
    public string? FileId { get; init; }
}

/// <summary>
/// 原片被改名（比如为了让 Jellyfin 默认播成品，人工给原片改名）后，台账按旧路径找不到它：在原来的目录里找回来。纯函数，单测覆盖。
/// 只凭「同目录、同大小」不够（原片被移走后，剩下的另一份等长视频会被认错），所以必须**文件身份一致**：
/// 建台账时记下原片的设备号 + inode（改名不变、复制会变），只认身份相同、大小相同的视频；台账没记身份（取不到）就不自动改绑。
/// 排除我们的成品和台账里别的条目用着的文件；恰好一个才算找到，多个（同一文件的多个硬链接）算「认不出」，一个都没有就当原片不在了。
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
        if (entry.SourceSize is not long size || size <= 0 || string.IsNullOrEmpty(entry.SourceFileId))
        {
            return (None, null);
        }

        var dir = System.IO.Path.GetDirectoryName(entry.SourcePath);
        var output = entry.OutputPath ?? entry.ExpectedOutputPath;
        var matches = candidates
            .Where(c => c.SizeBytes == size
                && string.Equals(c.FileId, entry.SourceFileId, StringComparison.Ordinal)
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
