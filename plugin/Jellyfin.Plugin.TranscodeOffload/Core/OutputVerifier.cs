using System;
using System.Collections.Generic;
using System.Globalization;
using System.Text.Json;

namespace Jellyfin.Plugin.TranscodeOffload.Core;

public sealed class ProbeStream
{
    public string Codec { get; set; } = string.Empty;
    public string? Profile { get; set; }
    public int? Level { get; set; }
    public int Width { get; set; }
    public int Height { get; set; }
    public string? ColorTransfer { get; set; }
    public int? Channels { get; set; }
}

public sealed class ProbeInfo
{
    public double? DurationSeconds { get; set; }
    public ProbeStream? Video { get; set; }
    public List<ProbeStream> Audio { get; set; } = new();
}

/// <summary>插件这边用 Jellyfin 自带的 ffprobe 独立校验成品（不只信转码服务的结果）。</summary>
public static class OutputVerifier
{
    public static ProbeInfo Parse(string ffprobeJson)
    {
        using var doc = JsonDocument.Parse(ffprobeJson);
        var root = doc.RootElement;
        var info = new ProbeInfo();
        if (root.TryGetProperty("format", out var fmt) && fmt.TryGetProperty("duration", out var dur))
        {
            info.DurationSeconds = ReadDouble(dur);
        }

        if (root.TryGetProperty("streams", out var streams) && streams.ValueKind == JsonValueKind.Array)
        {
            foreach (var s in streams.EnumerateArray())
            {
                var type = Str(s, "codec_type");
                var attached = s.TryGetProperty("disposition", out var disp) && disp.TryGetProperty("attached_pic", out var ap)
                               && ap.ValueKind == JsonValueKind.Number && ap.GetInt32() == 1;
                var ps = new ProbeStream
                {
                    Codec = Str(s, "codec_name") ?? string.Empty,
                    Profile = Str(s, "profile"),
                    Level = Int(s, "level"),
                    Width = Int(s, "width") ?? 0,
                    Height = Int(s, "height") ?? 0,
                    ColorTransfer = Str(s, "color_transfer"),
                    Channels = Int(s, "channels"),
                };
                if (type == "video" && !attached && info.Video is null)
                {
                    info.Video = ps;
                }
                else if (type == "audio")
                {
                    info.Audio.Add(ps);
                }
            }
        }

        return info;
    }

    public static List<string> Verify(ProbeInfo p, TargetSpec target, double? sourceDurationSeconds, double toleranceSeconds = 2.0, double toleranceRatio = 0.005)
    {
        var problems = new List<string>();
        var vt = target.Video;
        var v = p.Video;
        if (v is null)
        {
            problems.Add("没有视频流");
        }
        else
        {
            if (!string.Equals(v.Codec, vt.Codec, StringComparison.OrdinalIgnoreCase))
            {
                problems.Add("视频编码 " + v.Codec + "，要 " + vt.Codec);
            }

            var wantProfile = vt.Profile switch { "main10" => "main 10", "main" => "main", _ => vt.Profile };
            if (!string.Equals(v.Profile ?? string.Empty, wantProfile, StringComparison.OrdinalIgnoreCase))
            {
                problems.Add("profile " + v.Profile + "，要 " + vt.Profile);
            }

            var maxLevel = double.Parse(vt.Level, CultureInfo.InvariantCulture);
            var level = v.Level.HasValue ? (vt.Codec == "hevc" ? v.Level.Value / 30.0 : v.Level.Value / 10.0) : (double?)null;
            if (level is null || level.Value > maxLevel + 1e-9)
            {
                problems.Add("level " + (level?.ToString("0.#", CultureInfo.InvariantCulture) ?? "未知") + "，上限 " + vt.Level);
            }

            if (v.Width <= 0 || v.Height <= 0 || v.Width > vt.MaxWidth || v.Height > vt.MaxHeight)
            {
                problems.Add(string.Format(CultureInfo.InvariantCulture, "分辨率 {0}x{1}，上限 {2}x{3}", v.Width, v.Height, vt.MaxWidth, vt.MaxHeight));
            }

            var isHdr10 = string.Equals(v.ColorTransfer, "smpte2084", StringComparison.OrdinalIgnoreCase);
            if (vt.DynamicRange == "hdr10" && !isHdr10)
            {
                problems.Add("不是 HDR10（color_transfer=" + v.ColorTransfer + "）");
            }

            if (vt.DynamicRange == "sdr" && isHdr10)
            {
                problems.Add("要 SDR，成品是 HDR10");
            }
        }

        if (p.Audio.Count == 0)
        {
            problems.Add("没有音轨");
        }
        else
        {
            var a = p.Audio[0];
            if (!string.Equals(a.Codec, target.Audio.Codec, StringComparison.OrdinalIgnoreCase))
            {
                problems.Add("音频编码 " + a.Codec + "，要 " + target.Audio.Codec);
            }

            if ((a.Channels ?? 0) > target.Audio.Channels)
            {
                problems.Add("声道 " + a.Channels + "，上限 " + target.Audio.Channels);
            }
        }

        if (sourceDurationSeconds is double src && src > 0)
        {
            var tol = Math.Max(toleranceSeconds, toleranceRatio * src);
            if (p.DurationSeconds is null || Math.Abs(p.DurationSeconds.Value - src) > tol)
            {
                problems.Add(string.Format(CultureInfo.InvariantCulture, "时长 {0:0.0}s，原片 {1:0.0}s", p.DurationSeconds ?? 0, src));
            }
        }

        return problems;
    }

    private static string? Str(JsonElement e, string name)
        => e.TryGetProperty(name, out var v) && v.ValueKind == JsonValueKind.String ? v.GetString() : null;

    private static int? Int(JsonElement e, string name)
    {
        if (!e.TryGetProperty(name, out var v))
        {
            return null;
        }

        if (v.ValueKind == JsonValueKind.Number && v.TryGetInt32(out var i))
        {
            return i;
        }

        if (v.ValueKind == JsonValueKind.String && int.TryParse(v.GetString(), NumberStyles.Integer, CultureInfo.InvariantCulture, out var j))
        {
            return j;
        }

        return null;
    }

    private static double? ReadDouble(JsonElement v)
    {
        if (v.ValueKind == JsonValueKind.Number)
        {
            return v.GetDouble();
        }

        if (v.ValueKind == JsonValueKind.String && double.TryParse(v.GetString(), NumberStyles.Float, CultureInfo.InvariantCulture, out var d))
        {
            return d;
        }

        return null;
    }
}
