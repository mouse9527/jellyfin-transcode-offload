using System;
using System.Collections.Generic;
using System.Globalization;
using System.Linq;
using System.Text.RegularExpressions;

namespace Jellyfin.Plugin.TranscodeOffload.Core;

public sealed class Plan
{
    public bool Ok { get; init; }
    /// <summary>不能转时的原因（标出来给 Owner）：dv_p5_no_hdr10_base、hlg_not_supported、no_video。</summary>
    public string? Reason { get; init; }
    public TargetSpec? Target { get; init; }
    public string Label { get; init; } = string.Empty;
    public string Basename { get; init; } = string.Empty;
}

/// <summary>
/// 从原片信息定成品规格和文件名。规格标签照 Owner 2026-12-10：按规格命名（「2160p HEVC HDR10」），不写设备名。
/// 文件名：原片名形如「&lt;文件夹名&gt; - xxx」时用「&lt;文件夹名&gt; - &lt;标签&gt;」（符合 Jellyfin 多版本命名）；
/// 否则「&lt;原片名&gt; - &lt;标签&gt;」。手机上不做色调映射，所以 HDR10 原片出 HDR10，SDR 原片出 SDR。
/// </summary>
public static class TargetPlanner
{
    public static readonly int[] Classes = { 2160, 1440, 1080, 720, 480 };

    private static readonly Regex OutputName = new(@"^(?<base>.+) - (?<res>\d{3,4})p HEVC (?<dr>HDR10|SDR)$", RegexOptions.CultureInvariant);

    private static readonly HashSet<string> Hdr10Ranges = new(StringComparer.OrdinalIgnoreCase)
    {
        "HDR10", "HDR10Plus", "DOVIWithHDR10", "DOVIWithHDR10Plus", "DOVIWithELHDR10Plus",
    };

    private static readonly HashSet<string> HlgRanges = new(StringComparer.OrdinalIgnoreCase) { "HLG", "DOVIWithHLG" };

    public static bool IsOutputName(string fileNameWithoutExtension)
        => OutputName.IsMatch(fileNameWithoutExtension ?? string.Empty);

    public static int ResolutionClass(int width, int height)
    {
        if (width >= 3200 || height >= 1800)
        {
            return 2160;
        }

        if (width >= 2200 || height >= 1250)
        {
            return 1440;
        }

        if (width >= 1700 || height >= 900)
        {
            return 1080;
        }

        if (width >= 1100 || height >= 600)
        {
            return 720;
        }

        return 480;
    }

    public static (int Width, int Height) MaxSize(int cls) => cls switch
    {
        2160 => (3840, 2160),
        1440 => (2560, 1440),
        1080 => (1920, 1080),
        720 => (1280, 720),
        _ => (854, 480),
    };

    public static string? DynamicRange(VideoFacts v, out string? reason)
    {
        reason = null;
        if (v.DvProfile == 5 || (v.DvProfile.HasValue && v.DvBlCompatId == 0))
        {
            reason = "dv_p5_no_hdr10_base";
            return null;
        }

        var range = v.VideoRangeType ?? string.Empty;
        if (HlgRanges.Contains(range) || string.Equals(v.ColorTransfer, "arib-std-b67", StringComparison.OrdinalIgnoreCase))
        {
            reason = "hlg_not_supported";
            return null;
        }

        if (Hdr10Ranges.Contains(range) || string.Equals(v.ColorTransfer, "smpte2084", StringComparison.OrdinalIgnoreCase))
        {
            return "hdr10";
        }

        return "sdr";
    }

    public static Plan Make(MediaFacts facts, RuleSet rules)
    {
        var v = facts.Video;
        if (v is null || v.Width <= 0 || v.Height <= 0)
        {
            return new Plan { Ok = false, Reason = "no_video" };
        }

        var dr = DynamicRange(v, out var reason);
        if (dr is null)
        {
            return new Plan { Ok = false, Reason = reason };
        }

        var t = rules.Targets;
        var cls = ResolutionClass(v.Width, v.Height);
        var key = cls.ToString(CultureInfo.InvariantCulture);
        var (maxW, maxH) = MaxSize(cls);
        var bitrate = t.BitrateKbps[key];
        if (v.BitRate is int srcBps && srcBps > 0)
        {
            var cap = (int)(srcBps / 1000.0 * t.MaxSourceBitrateRatio);
            bitrate = Math.Min(bitrate, Math.Max(t.MinBitrateKbps, cap));
        }

        var profile = dr == "hdr10" || (v.BitDepth ?? 8) > 8 ? "main10" : "main";
        var srcChannels = facts.Audio.Count == 0 ? 2 : facts.Audio.Max(a => a.Channels ?? 2);
        var channels = Math.Max(1, Math.Min(t.AudioChannels, srcChannels));

        var target = new TargetSpec
        {
            Container = "mp4",
            Video = new VideoTarget
            {
                Codec = "hevc",
                Profile = profile,
                Level = t.Level[key],
                MaxWidth = maxW,
                MaxHeight = maxH,
                DynamicRange = dr,
                RateControl = t.RateControl,
                BitrateKbps = bitrate,
            },
            Audio = new AudioTarget
            {
                Codec = "aac",
                Channels = channels,
                BitrateKbps = channels > 2 ? t.AudioBitrateMultichannel : t.AudioBitrateStereo,
                Languages = t.AudioLanguages.Count > 0 ? new List<string>(t.AudioLanguages) : null,
            },
            Subtitles = new SubtitleTarget { Mode = t.SubtitleMode },
        };

        var label = string.Format(CultureInfo.InvariantCulture, "{0}p HEVC {1}", cls, dr == "hdr10" ? "HDR10" : "SDR");
        return new Plan { Ok = true, Target = target, Label = label, Basename = Basename(facts.Path, label) };
    }

    public static string Basename(string sourcePath, string label)
    {
        var stem = System.IO.Path.GetFileNameWithoutExtension(sourcePath);
        var folder = System.IO.Path.GetFileName(System.IO.Path.GetDirectoryName(sourcePath) ?? string.Empty);
        if (!string.IsNullOrEmpty(folder) && stem.StartsWith(folder + " - ", StringComparison.Ordinal))
        {
            return folder + " - " + label;
        }

        return stem + " - " + label;
    }
}
