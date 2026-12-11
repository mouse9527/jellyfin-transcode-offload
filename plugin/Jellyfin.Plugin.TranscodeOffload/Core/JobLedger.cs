using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;

namespace Jellyfin.Plugin.TranscodeOffload.Core;

public enum EntryState
{
    /// <summary>已提交给转码服务，服务端排队 / 在转 / 在校验。</summary>
    Submitted,
    /// <summary>服务端报成功，插件用 Jellyfin 自带 ffprobe 再校验一次。</summary>
    Verifying,
    /// <summary>校验通过，等 Jellyfin 索引成品、挂成同条目的版本。</summary>
    AwaitingLink,
    /// <summary>可重试的失败，到点重新提交。</summary>
    RetryWait,
    Done,
    Failed,
    Cancelled,
}

/// <summary>一部片（一个原片 + 一个规格标签）的台账。插件重启不丢：存在插件数据目录的 ledger.json。</summary>
public sealed class LedgerEntry
{
    public string Key { get; set; } = string.Empty;
    public string SourcePath { get; set; } = string.Empty;
    public string? SourceItemId { get; set; }
    public string Name { get; set; } = string.Empty;
    public string Label { get; set; } = string.Empty;
    public string Basename { get; set; } = string.Empty;
    public string ExpectedOutputPath { get; set; } = string.Empty;
    public string? OutputPath { get; set; }
    public string JobId { get; set; } = string.Empty;
    public int Attempt { get; set; } = 1;
    public bool ResubmitSameId { get; set; }
    public bool CancelRequested { get; set; }
    public EntryState State { get; set; }
    public string? RemoteState { get; set; }
    public double? Percent { get; set; }
    public double? Speed { get; set; }
    public double? EtaSeconds { get; set; }
    public string? Phase { get; set; }
    public string? Throttle { get; set; }
    public double? PausedSeconds { get; set; }
    public double? UploadPercent { get; set; }
    public string? AssignedTo { get; set; }
    /// <summary>调度服务挂起了这个任务（服务端仍是 queued）：原因、起始时间（UTC 字符串，原样）、累计被中止次数。没挂起为 null。</summary>
    public string? HoldReason { get; set; }
    public string? HoldSince { get; set; }
    public int? HoldStops { get; set; }
    /// <summary>服务端任务还在排队 / 在转时带的上次中止原因（例如 battery_low、device_stale、thermal）；不算插件层面的失败。</summary>
    public string? LastAbortCode { get; set; }
    public string? LastAbortMessage { get; set; }
    public string? ErrorCode { get; set; }
    public string? ErrorMessage { get; set; }
    public DateTime CreatedUtc { get; set; }
    public DateTime UpdatedUtc { get; set; }
    public DateTime? NextActionUtc { get; set; }
    /// <summary>RetryWait 的原因里不算失败的那种，例如 service_draining（转码服务暂停接单）；不记错误码。</summary>
    public string? WaitReason { get; set; }
    public DateTime? VerifiedUtc { get; set; }
    public int VerifyFailures { get; set; }
    /// <summary>output_primary / source_primary / jellyfin（Jellyfin 按文件名自己归了组，默认版本由它决定）。</summary>
    public string? LinkMode { get; set; }
    /// <summary>插件自己做的版本链接的日志（Jellyfin 按文件名归组时没有）。</summary>
    public LinkJournal? Link { get; set; }
    public int Priority { get; set; }
    public long? SourceSize { get; set; }
    public double? SourceDurationSeconds { get; set; }
    public List<string> Hits { get; set; } = new();
    public List<string> Notes { get; set; } = new();
    public TargetSpec Target { get; set; } = new();
}

/// <summary>不能自动转、要 Owner 看的片子（没读出流信息、光盘镜像、杜比视界 P5、HLG、归组冲突…）。</summary>
public sealed class FlaggedItem
{
    public string Path { get; set; } = string.Empty;
    public string Reason { get; set; } = string.Empty;
    public List<string> Hits { get; set; } = new();
    public DateTime UpdatedUtc { get; set; }
}

public sealed class LedgerData
{
    public List<LedgerEntry> Entries { get; set; } = new();
    public List<FlaggedItem> Flags { get; set; } = new();
}

public sealed class JobLedger
{
    private static readonly JsonSerializerOptions Json = new()
    {
        WriteIndented = true,
        Converters = { new JsonStringEnumConverter() },
        DefaultIgnoreCondition = JsonIgnoreCondition.WhenWritingNull,
    };

    private readonly object _lock = new();
    private readonly string _path;
    private LedgerData _data = new();

    public JobLedger(string path)
    {
        _path = path;
        Load();
    }

    public string FilePath => _path;

    public static string KeyFor(string sourcePath, string label)
    {
        var bytes = SHA256.HashData(Encoding.UTF8.GetBytes(sourcePath + "|" + label));
        return Convert.ToHexString(bytes, 0, 8).ToLowerInvariant();
    }

    public static string JobIdFor(string key, int attempt) => "jf-" + key + "-" + attempt.ToString(System.Globalization.CultureInfo.InvariantCulture);

    public void Load()
    {
        lock (_lock)
        {
            if (!File.Exists(_path))
            {
                _data = new LedgerData();
                return;
            }

            _data = JsonSerializer.Deserialize<LedgerData>(File.ReadAllText(_path), Json) ?? new LedgerData();
        }
    }

    public void Save()
    {
        lock (_lock)
        {
            var dir = Path.GetDirectoryName(_path);
            if (!string.IsNullOrEmpty(dir))
            {
                Directory.CreateDirectory(dir);
            }

            var tmp = _path + ".tmp";
            File.WriteAllText(tmp, JsonSerializer.Serialize(_data, Json));
            File.Move(tmp, _path, true);
        }
    }

    /// <summary>深拷贝，给接口和页面用（不和后台任务共享对象）。</summary>
    public LedgerData Snapshot()
    {
        lock (_lock)
        {
            return JsonSerializer.Deserialize<LedgerData>(JsonSerializer.Serialize(_data, Json), Json)!;
        }
    }

    /// <summary>单条的深拷贝，给接口返回用；没有这条返回 null。</summary>
    public LedgerEntry? SnapshotEntry(string key)
    {
        lock (_lock)
        {
            var e = _data.Entries.FirstOrDefault(x => x.Key == key);
            return e is null ? null : JsonSerializer.Deserialize<LedgerEntry>(JsonSerializer.Serialize(e, Json), Json);
        }
    }

    /// <summary>后台任务用：返回活对象的列表副本（对象本身是活的，调用方在同一把锁外串行使用）。</summary>
    public List<LedgerEntry> Entries()
    {
        lock (_lock)
        {
            return _data.Entries.ToList();
        }
    }

    public LedgerEntry? Find(string key)
    {
        lock (_lock)
        {
            return _data.Entries.FirstOrDefault(e => e.Key == key);
        }
    }

    public LedgerEntry? FindBySource(string sourcePath)
    {
        lock (_lock)
        {
            return _data.Entries.FirstOrDefault(e => string.Equals(e.SourcePath, sourcePath, StringComparison.Ordinal));
        }
    }

    public void Upsert(LedgerEntry entry)
    {
        lock (_lock)
        {
            var i = _data.Entries.FindIndex(e => e.Key == entry.Key);
            if (i >= 0)
            {
                _data.Entries[i] = entry;
            }
            else
            {
                _data.Entries.Add(entry);
            }
        }
    }

    public void SetFlag(string path, string reason, IEnumerable<string> hits, DateTime now)
    {
        lock (_lock)
        {
            var f = _data.Flags.FirstOrDefault(x => x.Path == path);
            if (f is null)
            {
                f = new FlaggedItem { Path = path };
                _data.Flags.Add(f);
            }

            f.Reason = reason;
            f.Hits = hits.ToList();
            f.UpdatedUtc = now;
        }
    }

    public void ClearFlag(string path)
    {
        lock (_lock)
        {
            _data.Flags.RemoveAll(x => x.Path == path);
        }
    }

    /// <summary>只删这个路径上这个原因的标记（同一路径别的原因不动），返回删没删。</summary>
    public bool ClearFlag(string path, string reason)
    {
        lock (_lock)
        {
            return _data.Flags.RemoveAll(x => x.Path == path && x.Reason == reason) > 0;
        }
    }

    public bool HasFlag(string path)
    {
        lock (_lock)
        {
            return _data.Flags.Any(x => x.Path == path);
        }
    }

    /// <summary>删掉某个原因的全部标记，返回删了几条。</summary>
    public int ClearFlagsWithReason(string reason)
    {
        lock (_lock)
        {
            return _data.Flags.RemoveAll(x => x.Reason == reason);
        }
    }
}
