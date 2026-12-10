using System.Collections.Generic;
using System.Text.Json;
using System.Text.Json.Serialization;

namespace Jellyfin.Plugin.TranscodeOffload.Core;

// 转码服务接口 v1（api/openapi.json）的 DTO。字段名和 schema 一一对应；请求里只有声明式规格，没有 ffmpeg 参数。

public sealed class VideoTarget
{
    [JsonPropertyName("codec")] public string Codec { get; set; } = "hevc";
    [JsonPropertyName("profile")] public string Profile { get; set; } = "main10";
    [JsonPropertyName("level")] public string Level { get; set; } = "5.1";
    [JsonPropertyName("max_width")] public int MaxWidth { get; set; } = 3840;
    [JsonPropertyName("max_height")] public int MaxHeight { get; set; } = 2160;
    [JsonPropertyName("dynamic_range")] public string DynamicRange { get; set; } = "hdr10";
    [JsonPropertyName("rate_control")] public string RateControl { get; set; } = "cbr";
    [JsonPropertyName("bitrate_kbps")] public int BitrateKbps { get; set; } = 35000;
}

public sealed class AudioTarget
{
    [JsonPropertyName("codec")] public string Codec { get; set; } = "aac";
    [JsonPropertyName("channels")] public int Channels { get; set; } = 6;
    [JsonPropertyName("bitrate_kbps")] public int BitrateKbps { get; set; } = 384;
    [JsonPropertyName("languages")] public List<string>? Languages { get; set; }
}

public sealed class SubtitleTarget
{
    [JsonPropertyName("mode")] public string Mode { get; set; } = "sidecar_text";
    [JsonPropertyName("languages")] public List<string>? Languages { get; set; }
}

public sealed class TargetSpec
{
    [JsonPropertyName("container")] public string Container { get; set; } = "mp4";
    [JsonPropertyName("video")] public VideoTarget Video { get; set; } = new();
    [JsonPropertyName("audio")] public AudioTarget Audio { get; set; } = new();
    [JsonPropertyName("subtitles")] public SubtitleTarget Subtitles { get; set; } = new();
}

public sealed class JobSource
{
    [JsonPropertyName("path")] public string Path { get; set; } = string.Empty;
    [JsonPropertyName("size_bytes")] public long? SizeBytes { get; set; }
    /// <summary>原片时长（秒，Jellyfin 的 RunTimeTicks），调度服务据此按目标码率估算成品大小、派单前查空间；不知道就不发。</summary>
    [JsonPropertyName("duration_s")] public double? DurationSeconds { get; set; }
}

public sealed class JobOutput
{
    [JsonPropertyName("basename")] public string Basename { get; set; } = string.Empty;
    [JsonPropertyName("directory")] public string? Directory { get; set; }
}

public sealed class JobRequest
{
    [JsonPropertyName("id")] public string Id { get; set; } = string.Empty;
    [JsonPropertyName("source")] public JobSource Source { get; set; } = new();
    [JsonPropertyName("output")] public JobOutput Output { get; set; } = new();
    [JsonPropertyName("target")] public TargetSpec Target { get; set; } = new();
    [JsonPropertyName("priority")] public int? Priority { get; set; }
}

public sealed class ErrorBody
{
    [JsonPropertyName("code")] public string Code { get; set; } = "internal";
    [JsonPropertyName("message")] public string Message { get; set; } = string.Empty;
    [JsonPropertyName("retryable")] public bool Retryable { get; set; }
}

public sealed class ErrorEnvelope
{
    [JsonPropertyName("error")] public ErrorBody? Error { get; set; }
}

public sealed class JobProgress
{
    [JsonPropertyName("percent")] public double? Percent { get; set; }
    [JsonPropertyName("speed")] public double? Speed { get; set; }
    [JsonPropertyName("out_time_s")] public double? OutTimeSeconds { get; set; }
    [JsonPropertyName("eta_s")] public double? EtaSeconds { get; set; }
    /// <summary>可选：encoding / verifying / uploading（手机传回成品时是 uploading）。</summary>
    [JsonPropertyName("phase")] public string? Phase { get; set; }
    /// <summary>可选：温控档位 none / reduced / paused（暂停时任务仍是 running）。</summary>
    [JsonPropertyName("throttle")] public string? Throttle { get; set; }
    [JsonPropertyName("paused_s")] public double? PausedSeconds { get; set; }
    [JsonPropertyName("upload_percent")] public double? UploadPercent { get; set; }
}

public sealed class Sidecar
{
    [JsonPropertyName("path")] public string Path { get; set; } = string.Empty;
    [JsonPropertyName("language")] public string? Language { get; set; }
    [JsonPropertyName("format")] public string Format { get; set; } = "srt";
    [JsonPropertyName("origin")] public string Origin { get; set; } = "embedded";
}

public sealed class SkippedSubtitle
{
    [JsonPropertyName("codec")] public string Codec { get; set; } = string.Empty;
    [JsonPropertyName("language")] public string? Language { get; set; }
    [JsonPropertyName("reason")] public string Reason { get; set; } = string.Empty;
}

public sealed class JobResult
{
    [JsonPropertyName("path")] public string Path { get; set; } = string.Empty;
    [JsonPropertyName("size_bytes")] public long SizeBytes { get; set; }
    [JsonPropertyName("sidecars")] public List<Sidecar> Sidecars { get; set; } = new();
    [JsonPropertyName("skipped_subtitles")] public List<SkippedSubtitle> SkippedSubtitles { get; set; } = new();
}

public sealed class RemoteJob
{
    [JsonPropertyName("id")] public string Id { get; set; } = string.Empty;
    [JsonPropertyName("state")] public string State { get; set; } = string.Empty;
    [JsonPropertyName("attempts")] public int Attempts { get; set; }
    [JsonPropertyName("assigned_to")] public string? AssignedTo { get; set; }
    [JsonPropertyName("progress")] public JobProgress? Progress { get; set; }
    /// <summary>queued 时可能带：上次被中止的原因（battery_low / device_stale / thermal…），任务已重新排队。</summary>
    [JsonPropertyName("error")] public ErrorBody? Error { get; set; }
    [JsonPropertyName("result")] public JobResult? Result { get; set; }
    /// <summary>可选：调度服务挂起了这个任务（state 仍是 queued）。0.1.0.0 插件没有这个字段，按 queued 处理。</summary>
    [JsonPropertyName("hold")] public JobHold? Hold { get; set; }
}

/// <summary>调度服务把任务挂起（例如手机电量低、设备状态过期）：任务仍是 queued，条件恢复后再派。只用于显示。</summary>
public sealed class JobHold
{
    [JsonPropertyName("reason")] public string? Reason { get; set; }
    /// <summary>挂起起始时间（UTC，RFC 3339），原样保留字符串。</summary>
    [JsonPropertyName("since")] public string? Since { get; set; }
    /// <summary>这个任务累计被中止的次数。</summary>
    [JsonPropertyName("stops")] public int? Stops { get; set; }
}

public sealed class VideoCapability
{
    [JsonPropertyName("codec")] public string Codec { get; set; } = string.Empty;
    [JsonPropertyName("profiles")] public List<string> Profiles { get; set; } = new();
    [JsonPropertyName("max_level")] public string MaxLevel { get; set; } = "0";
    [JsonPropertyName("max_width")] public int MaxWidth { get; set; }
    [JsonPropertyName("max_height")] public int MaxHeight { get; set; }
    [JsonPropertyName("dynamic_ranges")] public List<string> DynamicRanges { get; set; } = new();
}

public sealed class Capabilities
{
    [JsonPropertyName("api_version")] public string ApiVersion { get; set; } = string.Empty;
    [JsonPropertyName("implementation")] public string Implementation { get; set; } = string.Empty;
    [JsonPropertyName("healthy")] public bool Healthy { get; set; }
    [JsonPropertyName("accepting")] public bool Accepting { get; set; }
    [JsonPropertyName("health_reasons")] public List<string> HealthReasons { get; set; } = new();
    [JsonPropertyName("running")] public int Running { get; set; }
    [JsonPropertyName("queued")] public int Queued { get; set; }
    [JsonPropertyName("instance")] public string? Instance { get; set; }
    [JsonPropertyName("video")] public List<VideoCapability> Video { get; set; } = new();
    [JsonPropertyName("workers")] public List<WorkerStatus>? Workers { get; set; }
}

public sealed class WorkerStatus
{
    [JsonPropertyName("name")] public string Name { get; set; } = string.Empty;
    [JsonPropertyName("healthy")] public bool Healthy { get; set; }
    [JsonPropertyName("accepting")] public bool Accepting { get; set; }
    [JsonPropertyName("health_reasons")] public List<string> HealthReasons { get; set; } = new();
    [JsonPropertyName("last_seen_at")] public string? LastSeenAt { get; set; }
    [JsonPropertyName("job_id")] public string? JobId { get; set; }
    [JsonPropertyName("ffmpeg_version")] public string? FfmpegVersion { get; set; }
    [JsonPropertyName("device")] public DeviceStatus? Device { get; set; }
}

/// <summary>手机的设备状态（温度、电量、充电、温控档位）；读不到的项为 null。只用于显示。</summary>
public sealed class DeviceStatus
{
    [JsonPropertyName("battery_temp_c")] public double? BatteryTempC { get; set; }
    [JsonPropertyName("battery_level")] public int? BatteryLevel { get; set; }
    [JsonPropertyName("charging")] public bool? Charging { get; set; }
    /// <summary>供电来源列表（ac / usb / wireless / dock）；空列表 = 没插电；null = 读不到（或旧版 worker 不报）。插电 = 含 ac 或 usb。</summary>
    [JsonPropertyName("plugged")] public List<string>? Plugged { get; set; }
    [JsonPropertyName("cpu_temp_c")] public double? CpuTempC { get; set; }
    [JsonPropertyName("thermal_status")] public int? ThermalStatus { get; set; }
    [JsonPropertyName("throttle")] public string? Throttle { get; set; }
    [JsonPropertyName("updated_at")] public string? UpdatedAt { get; set; }
}

public static class ApiJson
{
    public static readonly JsonSerializerOptions Options = new()
    {
        DefaultIgnoreCondition = JsonIgnoreCondition.WhenWritingNull,
    };
}
