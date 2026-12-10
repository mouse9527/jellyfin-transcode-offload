using System.Collections.Generic;

namespace Jellyfin.Plugin.TranscodeOffload.Core;

// 判定用的媒体信息：和 Jellyfin 类型解耦，规则和规划都是纯函数，单测直接构造。

public sealed class VideoFacts
{
    public string Codec { get; set; } = string.Empty;
    public string? Profile { get; set; }
    /// <summary>ffprobe 的整数 level（HEVC = level×30，例如 153 = 5.1）。</summary>
    public double? Level { get; set; }
    public int Width { get; set; }
    public int Height { get; set; }
    public int? BitDepth { get; set; }
    public string? PixelFormat { get; set; }
    public string? ColorTransfer { get; set; }
    /// <summary>Jellyfin 的 VideoRangeType 名称（SDR、HDR10、HLG、DOVI、DOVIWithHDR10…）。</summary>
    public string? VideoRangeType { get; set; }
    public int? DvProfile { get; set; }
    public int? DvBlCompatId { get; set; }
    public bool RpuPresent { get; set; }
    public int? BitRate { get; set; }
}

public sealed class AudioFacts
{
    public string Codec { get; set; } = string.Empty;
    public int? Channels { get; set; }
    public string? Language { get; set; }
}

public sealed class SubtitleFacts
{
    public string Codec { get; set; } = string.Empty;
    public string? Language { get; set; }
    public bool IsText { get; set; }
    public bool IsExternal { get; set; }
}

public sealed class MediaFacts
{
    public string Path { get; set; } = string.Empty;
    public double? DurationSeconds { get; set; }
    public long? SizeBytes { get; set; }
    public VideoFacts? Video { get; set; }
    public List<AudioFacts> Audio { get; set; } = new();
    public List<SubtitleFacts> Subtitles { get; set; } = new();
}
