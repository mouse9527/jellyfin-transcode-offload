using System;
using System.Collections.Generic;
using System.Linq;

namespace Jellyfin.Plugin.TranscodeOffload.Core;

public enum Tier
{
    /// <summary>不转：三端都能直接播放。</summary>
    None,
    /// <summary>服务端实时转码能撑住（4K 以下的视频问题、或只是音频问题）。</summary>
    Realtime,
    /// <summary>必须离线转：4K 的视频 / 字幕问题。</summary>
    Must,
    /// <summary>Jellyfin 没读出流信息。</summary>
    Unknown,
    /// <summary>光盘镜像等不支持的格式。</summary>
    Unsupported,
}

public sealed class Verdict
{
    public Tier Tier { get; init; }
    public IReadOnlyList<string> Hits { get; init; } = Array.Empty<string>();
    public bool Uhd { get; init; }

    public string TierName => Tier switch
    {
        Tier.Must => "must",
        Tier.Realtime => "realtime",
        Tier.None => "none",
        Tier.Unknown => "unknown",
        _ => "unsupported",
    };
}

/// <summary>
/// 规则和 M-721 transcode-scan 的 classify_one 一致：
/// V_HEVC_LEVEL、V_DOVI_P5、V_DOVI_RPU、V_CODEC、V_H264_10BIT、S_GRAPHIC_ONLY 是视频类（4K 判「必须转」，4K 以下「实时能撑住」）；
/// 只命中 A_NO_DIRECT 判「实时能撑住」。
/// </summary>
public static class RuleEvaluator
{
    public static readonly IReadOnlySet<string> VideoRules = new HashSet<string>
    {
        "V_HEVC_LEVEL", "V_DOVI_P5", "V_DOVI_RPU", "V_CODEC", "V_H264_10BIT", "S_GRAPHIC_ONLY",
    };

    public static Verdict Evaluate(MediaFacts facts, RuleSet rules)
    {
        var ext = System.IO.Path.GetExtension(facts.Path ?? string.Empty).ToLowerInvariant();
        if (rules.UnsupportedExts.Any(e => string.Equals(e, ext, StringComparison.OrdinalIgnoreCase)))
        {
            return new Verdict { Tier = Tier.Unsupported, Hits = new[] { "UNSUPPORTED_CONTAINER" } };
        }

        var v = facts.Video;
        if (v is null || string.IsNullOrEmpty(v.Codec))
        {
            return new Verdict { Tier = Tier.Unknown, Hits = new[] { "NO_STREAM_INFO" } };
        }

        var codec = v.Codec.ToLowerInvariant();
        var uhd = v.Width >= rules.UhdMinWidth || v.Height >= rules.UhdMinHeight;
        var hits = new List<string>();

        if (codec == "hevc" && v.Level.HasValue && v.Level.Value > rules.HevcMaxLevel)
        {
            hits.Add("V_HEVC_LEVEL");
        }

        if (v.DvProfile.HasValue)
        {
            if (v.DvProfile == 5 || v.DvBlCompatId == 0)
            {
                hits.Add("V_DOVI_P5");
            }
            else if (v.RpuPresent)
            {
                hits.Add("V_DOVI_RPU");
            }
        }

        if (!rules.DirectVideoCodecs.Contains(codec, StringComparer.OrdinalIgnoreCase))
        {
            hits.Add("V_CODEC");
        }

        var profile = (v.Profile ?? string.Empty).ToLowerInvariant();
        var pix = v.PixelFormat ?? string.Empty;
        if (codec == "h264" && (profile.Contains("10", StringComparison.Ordinal) || profile.Contains("4:2:2", StringComparison.Ordinal)
                                || profile.Contains("4:4:4", StringComparison.Ordinal) || pix.Contains("10", StringComparison.Ordinal)
                                || pix.Contains("12", StringComparison.Ordinal) || (v.BitDepth ?? 8) > 8))
        {
            hits.Add("V_H264_10BIT");
        }

        var internalSubs = facts.Subtitles.Where(s => !s.IsExternal).ToList();
        var hasExternal = facts.Subtitles.Any(s => s.IsExternal);
        if (internalSubs.Count > 0 && !hasExternal
            && internalSubs.All(s => rules.GraphicSubCodecs.Contains(s.Codec, StringComparer.OrdinalIgnoreCase)))
        {
            hits.Add("S_GRAPHIC_ONLY");
        }

        if (facts.Audio.Count > 0 && !facts.Audio.Any(a => rules.DirectAudioCodecs.Contains(a.Codec, StringComparer.OrdinalIgnoreCase)))
        {
            hits.Add("A_NO_DIRECT");
        }

        Tier tier;
        if (hits.Any(VideoRules.Contains))
        {
            tier = uhd ? Tier.Must : Tier.Realtime;
        }
        else
        {
            tier = hits.Count > 0 ? Tier.Realtime : Tier.None;
        }

        return new Verdict { Tier = tier, Hits = hits, Uhd = uhd };
    }

    public static bool ShouldTranscode(Verdict verdict, RuleSet rules)
        => rules.TranscodeTiers.Contains(verdict.TierName, StringComparer.OrdinalIgnoreCase);
}
