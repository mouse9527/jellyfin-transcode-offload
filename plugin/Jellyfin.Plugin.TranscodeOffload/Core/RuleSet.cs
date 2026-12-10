using System;
using System.Collections.Generic;
using System.Text.Json;
using System.Text.Json.Serialization;

namespace Jellyfin.Plugin.TranscodeOffload.Core;

/// <summary>
/// 判定口径（和 M-721 的 rules.json 一致）加上成品规格表。默认值写在代码里；
/// 插件配置里的 RulesJson 只需写要改的字段，没写的保持默认。
/// </summary>
public sealed class RuleSet
{
    [JsonPropertyName("hevc_max_level")] public int HevcMaxLevel { get; set; } = 153;
    [JsonPropertyName("uhd_min_width")] public int UhdMinWidth { get; set; } = 3200;
    [JsonPropertyName("uhd_min_height")] public int UhdMinHeight { get; set; } = 1800;
    [JsonPropertyName("direct_video_codecs")] public List<string> DirectVideoCodecs { get; set; } = new() { "h264", "hevc" };
    [JsonPropertyName("direct_audio_codecs")] public List<string> DirectAudioCodecs { get; set; } = new() { "aac", "ac3", "eac3", "mp3", "opus", "flac" };
    [JsonPropertyName("graphic_sub_codecs")] public List<string> GraphicSubCodecs { get; set; } = new()
    {
        "hdmv_pgs_subtitle", "pgssub", "dvd_subtitle", "dvdsub", "dvb_subtitle", "dvbsub", "xsub",
    };
    [JsonPropertyName("unsupported_exts")] public List<string> UnsupportedExts { get; set; } = new() { ".iso" };

    /// <summary>哪些档位自动转。Owner 2026-12-10：只转「必须转」，「实时能撑住」的不转。</summary>
    [JsonPropertyName("transcode_tiers")] public List<string> TranscodeTiers { get; set; } = new() { "must" };

    /// <summary>文件最后修改后至少这么久才处理（还在拷贝的不碰）。</summary>
    [JsonPropertyName("min_file_age_minutes")] public int MinFileAgeMinutes { get; set; } = 10;

    /// <summary>入库这么多天内的算新片，优先转（Owner：新片优先）。</summary>
    [JsonPropertyName("new_item_days")] public int NewItemDays { get; set; } = 7;
    [JsonPropertyName("new_item_priority")] public int NewItemPriority { get; set; } = 10;

    [JsonPropertyName("targets")] public TargetTable Targets { get; set; } = new();

    public static RuleSet Load(string? json)
    {
        if (string.IsNullOrWhiteSpace(json))
        {
            return new RuleSet();
        }

        var rules = JsonSerializer.Deserialize<RuleSet>(json) ?? throw new ArgumentException("rules JSON 是空的");
        rules.Validate();
        return rules;
    }

    public void Validate()
    {
        if (HevcMaxLevel <= 0 || UhdMinWidth <= 0 || UhdMinHeight <= 0)
        {
            throw new ArgumentException("hevc_max_level / uhd_min_* 必须为正数");
        }

        foreach (var tier in TranscodeTiers)
        {
            if (tier != "must" && tier != "realtime")
            {
                throw new ArgumentException("transcode_tiers 只能是 must / realtime：" + tier);
            }
        }

        foreach (var cls in TargetPlanner.Classes)
        {
            if (!Targets.BitrateKbps.ContainsKey(cls.ToString(System.Globalization.CultureInfo.InvariantCulture))
                || !Targets.Level.ContainsKey(cls.ToString(System.Globalization.CultureInfo.InvariantCulture)))
            {
                throw new ArgumentException("targets.bitrate_kbps / targets.level 缺少 " + cls);
            }
        }
    }
}

public sealed class TargetTable
{
    /// <summary>按分辨率档的视频码率（kbps）。2160 = M-707 整片用的 35M（level 5.1 上限内）。</summary>
    [JsonPropertyName("bitrate_kbps")] public Dictionary<string, int> BitrateKbps { get; set; } = new()
    {
        ["2160"] = 35000, ["1440"] = 16000, ["1080"] = 10000, ["720"] = 6000, ["480"] = 3000,
    };

    [JsonPropertyName("level")] public Dictionary<string, string> Level { get; set; } = new()
    {
        ["2160"] = "5.1", ["1440"] = "5.1", ["1080"] = "4.1", ["720"] = "4.1", ["480"] = "4.1",
    };

    /// <summary>原片码率已知时，成品码率不超过原片的这么多倍（低码率原片不放大）。</summary>
    [JsonPropertyName("max_source_bitrate_ratio")] public double MaxSourceBitrateRatio { get; set; } = 1.5;
    [JsonPropertyName("min_bitrate_kbps")] public int MinBitrateKbps { get; set; } = 2000;
    [JsonPropertyName("rate_control")] public string RateControl { get; set; } = "cbr";
    [JsonPropertyName("audio_channels")] public int AudioChannels { get; set; } = 6;
    [JsonPropertyName("audio_bitrate_kbps_multichannel")] public int AudioBitrateMultichannel { get; set; } = 384;
    [JsonPropertyName("audio_bitrate_kbps_stereo")] public int AudioBitrateStereo { get; set; } = 192;
    [JsonPropertyName("audio_languages")] public List<string> AudioLanguages { get; set; } = new() { "chi", "zho", "chs", "cht", "eng" };
    [JsonPropertyName("subtitle_mode")] public string SubtitleMode { get; set; } = "sidecar_text";
}
