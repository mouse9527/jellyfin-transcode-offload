using System;
using System.Collections.Generic;
using System.Linq;

namespace Jellyfin.Plugin.TranscodeOffload.Core;

public enum LinkDecision
{
    /// <summary>成品还没被 Jellyfin 索引，下一轮再试。</summary>
    Wait,
    /// <summary>Jellyfin 已经把两个文件归成一个条目（文件名多版本，或之前链接过）。</summary>
    AlreadyGrouped,
    LinkOutputPrimary,
    LinkSourcePrimary,
    SourceMissing,
    /// <summary>原片或成品已经属于别的版本组，不自动动，标给 Owner。</summary>
    Conflict,
    /// <summary>
    /// Jellyfin 已按文件名归组，默认播的不是成品（原片和文件夹同名而当主版本，或按文件名排序原片排在成品前面）：
    /// Owner 2026-12-10 决定接受（同名、不同名两类都接受），只标记 default_is_source 并在插件页列出，算完成。
    /// </summary>
    GroupedSourceDefault,
}

/// <summary>台账状态机（纯函数，单测覆盖）。服务端的重试（换手机）由调度服务做；这里只管插件层面的重新提交。</summary>
public static class JobStateMachine
{
    public static readonly TimeSpan RetryBackoff = TimeSpan.FromHours(1);
    public static readonly TimeSpan SubmitRetryBackoff = TimeSpan.FromMinutes(10);

    /// <summary>转码服务暂停接单（drain）时 POST /v1/jobs 回的错误码（503，retryable）。</summary>
    public const string DrainingCode = "draining";

    /// <summary>LedgerEntry.WaitReason：转码服务暂停接单，到点用同一个 id 重交。</summary>
    public const string ServiceDrainingReason = "service_draining";
    public const int MaxVerifyFailures = 30;

    /// <summary>按文件名归组、默认播的不是成品时给人看的说明（Owner 2026-12-10 决定接受）。</summary>
    public const string SourceDefaultHint =
        "Jellyfin 按文件名归组，默认播的不是成品（原片文件名和文件夹名相同而当主版本，或按文件名排序原片排在成品前面）。"
        + "插件改不了这个顺序；按 Owner 决定接受默认播原片，不改原片文件名、不改成品命名：看的时候在版本里手动选成品";

    /// <summary>
    /// 同上，但开着播放时自动选版本（M-776）：按开关口径不算待人工（M-811）。能不能自动换取决于客户端和开着哪个子开关
    /// （例如只开服务端重排时，Jellyfin Web 12.4 播放带 MediaSourceId，不会自动换），所以不承诺一定不用手选。
    /// </summary>
    public const string SourceDefaultAutoSelectHint =
        "Jellyfin 按文件名归组，默认排在前面的是原片。已开播放时自动选版本（M-776），按开关不算待人工；"
        + "能不能自动换成品取决于客户端和当前开着的子开关（例如只开服务端重排时，网页播放不会自动换）。"
        + "没自动换、原片又放不了时，在版本里手动选成品";

    public const string SourceDefaultCode = "default_is_source";

    public static string SourceDefaultMessage(bool autoSelect) => autoSelect ? SourceDefaultAutoSelectHint : SourceDefaultHint;

    public static void ApplyRemote(LedgerEntry e, RemoteJob remote, DateTime now, int maxAttempts)
    {
        e.RemoteState = remote.State;
        e.AssignedTo = remote.AssignedTo;

        // 排队中的任务没在转：被中止后重新排队时，调度服务可能还带着上次那一刻的进度（M-811），
        // 重派会从 0% 开始（不续转），这里不留旧进度，免得页面显示成「已经转到 5%」
        var progress = remote.State == "queued" ? null : remote.Progress;
        e.Percent = progress?.Percent;
        e.Speed = progress?.Speed;
        e.EtaSeconds = progress?.EtaSeconds;
        e.Phase = progress?.Phase;
        e.Throttle = progress?.Throttle;
        e.PausedSeconds = progress?.PausedSeconds;
        e.UploadPercent = progress?.UploadPercent;
        e.UpdatedUtc = now;
        e.ResubmitSameId = false;
        e.WaitReason = null;

        // 挂起（hold）和上次中止原因只用于显示，不影响状态：挂起的任务服务端仍报 queued，插件照常按排队等，不重交
        e.HoldReason = remote.Hold?.Reason;
        e.HoldSince = remote.Hold?.Since;
        e.HoldStops = remote.Hold?.Stops;
        e.LastAbortCode = null;
        e.LastAbortMessage = null;
        switch (remote.State)
        {
            case "queued":
            case "running":
            case "verifying":
                e.State = EntryState.Submitted;
                // 被中止后重新排队的任务：error 里是上次中止的原因（不是失败，不写 ErrorCode）
                e.LastAbortCode = remote.Error?.Code;
                e.LastAbortMessage = remote.Error?.Message;
                break;
            case "succeeded":
                if (remote.Result is null || string.IsNullOrEmpty(remote.Result.Path))
                {
                    Fail(e, "bad_result", "转码服务报成功但没有成品路径", now);
                    break;
                }

                e.OutputPath = remote.Result.Path;
                e.Notes = remote.Result.SkippedSubtitles
                    .Select(s => "字幕没转：" + s.Codec + (s.Language is null ? string.Empty : "/" + s.Language) + "（" + s.Reason + "）")
                    .Concat(remote.Result.Sidecars.Select(s => "外挂字幕：" + System.IO.Path.GetFileName(s.Path)))
                    .ToList();
                e.ErrorCode = null;
                e.ErrorMessage = null;
                e.State = EntryState.Verifying;
                e.VerifyFailures = 0;
                break;
            case "failed":
                var err = remote.Error ?? new ErrorBody { Code = "internal", Message = "转码服务没给原因", Retryable = true };
                ApplyFailure(e, err.Code, err.Message, err.Retryable, now, maxAttempts);
                break;
            case "cancelled":
                if (e.CancelRequested)
                {
                    e.State = EntryState.Cancelled;
                }
                else
                {
                    ApplyFailure(e, "cancelled_remote", "转码服务那边取消了", true, now, maxAttempts);
                }

                break;
            default:
                ApplyFailure(e, "bad_state", "转码服务返回未知状态 " + remote.State, true, now, maxAttempts);
                break;
        }
    }

    public static void ApplyFailure(LedgerEntry e, string code, string message, bool retryable, DateTime now, int maxAttempts)
    {
        e.ErrorCode = code;
        e.ErrorMessage = message;
        e.UpdatedUtc = now;
        if (retryable && e.Attempt < maxAttempts)
        {
            e.State = EntryState.RetryWait;
            e.NextActionUtc = now + RetryBackoff;
        }
        else
        {
            e.State = EntryState.Failed;
            e.NextActionUtc = null;
        }
    }

    /// <summary>服务端查不到这个任务（调度服务的库丢了之类）：按可重试失败处理。</summary>
    public static void ApplyMissing(LedgerEntry e, DateTime now, int maxAttempts)
        => ApplyFailure(e, "remote_missing", "转码服务里没有这个任务了", true, now, maxAttempts);

    /// <summary>提交本身失败。连不上 / 503 用同一个 id 稍后再交，不算次数；400/409/422 直接失败。
    /// 503 draining（转码服务暂停接单）不算失败，见 <see cref="ApplyServiceDraining"/>。</summary>
    public static void ApplySubmitError(LedgerEntry e, string code, string message, bool retryable, DateTime now)
    {
        if (retryable && string.Equals(code, DrainingCode, StringComparison.Ordinal))
        {
            ApplyServiceDraining(e, now);
            return;
        }

        e.WaitReason = null;
        e.ErrorCode = code;
        e.ErrorMessage = message;
        e.UpdatedUtc = now;
        if (retryable)
        {
            e.State = EntryState.RetryWait;
            e.ResubmitSameId = true;
            e.NextActionUtc = now + SubmitRetryBackoff;
        }
        else
        {
            e.State = EntryState.Failed;
            e.NextActionUtc = null;
        }
    }

    /// <summary>
    /// 这次提交没交上，因为转码服务暂停接单（drain，例如片库整理期间）：不算失败——不写错误码、不加次数，
    /// 到点用同一个 id 重交（这个 id 服务端没有收下）。之前留下的错误信息不动。
    /// </summary>
    public static void ApplyServiceDraining(LedgerEntry e, DateTime now)
    {
        e.State = EntryState.RetryWait;
        e.ResubmitSameId = true;
        e.WaitReason = ServiceDrainingReason;
        e.NextActionUtc = now + SubmitRetryBackoff;
        e.UpdatedUtc = now;
    }

    public static bool RetryDue(LedgerEntry e, DateTime now)
        => e.State == EntryState.RetryWait && (e.NextActionUtc ?? now) <= now;

    /// <summary>重新提交前：上次没交上就用同一个 id，否则换一个新 id（attempt + 1）。</summary>
    public static void PrepareResubmit(LedgerEntry e, DateTime now, bool force = false)
    {
        if (force || !e.ResubmitSameId)
        {
            e.Attempt++;
            e.JobId = JobLedger.JobIdFor(e.Key, e.Attempt);
        }

        e.ResubmitSameId = false;
        e.WaitReason = null;
        e.CancelRequested = false;
        e.State = EntryState.Submitted;
        e.RemoteState = null;
        e.Percent = e.Speed = e.EtaSeconds = e.PausedSeconds = e.UploadPercent = null;
        e.Phase = e.Throttle = null;
        e.HoldReason = e.HoldSince = null;
        e.HoldStops = null;
        e.LastAbortCode = e.LastAbortMessage = null;
        e.NextActionUtc = null;
        e.UpdatedUtc = now;
    }

    /// <summary>problems == null 表示这次读不了成品（NFS 属性缓存还没刷新等），下一轮再试，连续太多次才失败。</summary>
    public static void ApplyVerify(LedgerEntry e, IReadOnlyList<string>? problems, DateTime now)
    {
        e.UpdatedUtc = now;
        if (problems is null)
        {
            e.VerifyFailures++;
            if (e.VerifyFailures >= MaxVerifyFailures)
            {
                e.State = EntryState.Failed;
                e.ErrorCode = "verify_unreadable";
                e.ErrorMessage = "Jellyfin 这边一直读不了成品：" + e.OutputPath;
            }

            return;
        }

        if (problems.Count == 0)
        {
            e.State = EntryState.AwaitingLink;
            e.VerifiedUtc = now;
            return;
        }

        e.State = EntryState.Failed;
        e.ErrorCode = "verify_failed";
        e.ErrorMessage = "Jellyfin ffprobe 校验不过：" + string.Join("; ", problems);
    }

    /// <param name="autoSelect">播放时自动选版本（M-776）开着：<c>default_is_source</c> 的说明改成「按开关不算待人工，能不能自动换取决于客户端和开关」。</param>
    public static void ApplyLink(LedgerEntry e, LinkDecision d, DateTime now, bool autoSelect = false)
    {
        e.UpdatedUtc = now;
        switch (d)
        {
            case LinkDecision.AlreadyGrouped:
                e.State = EntryState.Done;
                e.LinkMode ??= "jellyfin";
                e.ErrorCode = e.ErrorMessage = null;
                break;
            case LinkDecision.LinkOutputPrimary:
                e.State = EntryState.Done;
                e.LinkMode = "output_primary";
                e.ErrorCode = e.ErrorMessage = null;
                break;
            case LinkDecision.LinkSourcePrimary:
                e.State = EntryState.Done;
                e.LinkMode = "source_primary";
                e.ErrorCode = e.ErrorMessage = null;
                break;
            case LinkDecision.GroupedSourceDefault:
                // Owner 已接受：算完成（Jellyfin 已归组），只留标记 default_is_source 并在插件页列出；
                // 对账时主版本变成成品就清掉标记（见 AlreadyGrouped）
                e.State = EntryState.Done;
                e.LinkMode ??= "jellyfin";
                e.ErrorCode = SourceDefaultCode;
                e.ErrorMessage = SourceDefaultMessage(autoSelect);
                break;
            case LinkDecision.SourceMissing:
                e.State = EntryState.Failed;
                e.ErrorCode = "source_missing";
                e.ErrorMessage = "Jellyfin 里找不到原片条目";
                break;
            case LinkDecision.Conflict:
                e.State = EntryState.Failed;
                e.ErrorCode = "link_conflict";
                e.ErrorMessage = "原片或成品已经属于别的版本组，没有自动链接";
                break;
            default:
                break;
        }
    }

    /// <summary>
    /// 挂版本（跟踪里的 AwaitingLink）判定之后改「待人工」标记：归组冲突加 <c>link_conflict</c>；默认播原片时，
    /// 自动选版本（M-776）关着加 <c>default_is_source</c>，开着只清这个路径上的 <c>default_is_source</c>（M-811，
    /// 同一路径别的原因，例如 <c>no_stream_info</c>，不能被顺手删掉）；其余完成的按原来的口径清掉这个路径的标记。
    /// </summary>
    public static void ApplyLinkFlags(JobLedger ledger, LedgerEntry e, LinkDecision d, bool autoSelect, DateTime now)
    {
        switch (d)
        {
            case LinkDecision.Conflict:
                ledger.SetFlag(e.SourcePath, "link_conflict", e.Hits, now);
                break;
            case LinkDecision.GroupedSourceDefault when autoSelect:
                ledger.ClearFlag(e.SourcePath, SourceDefaultCode);
                break;
            case LinkDecision.GroupedSourceDefault:
                ledger.SetFlag(e.SourcePath, SourceDefaultCode, e.Hits, now);
                break;
            default:
                if (e.State == EntryState.Done)
                {
                    ledger.ClearFlag(e.SourcePath);
                }

                break;
        }
    }

    /// <summary>
    /// 「待人工」里 <c>default_is_source</c> 的去留跟着自动选版本（M-776）的开关走（M-811）：
    /// 开着时删掉这类标记、完成单上的说明改成「按开关不算待人工、能不能自动换取决于客户端和开关」；关掉后按原来的口径重新列进待人工、说明换回「手动选成品」。
    /// 只动完成且带 <c>default_is_source</c> 的单子和这个原因的标记，不改判定规则，也不动别的标记。返回改了几处（0 = 不用存）。
    /// </summary>
    public static int SyncSourceDefaultFlags(JobLedger ledger, bool autoSelect, DateTime now)
    {
        var changed = autoSelect ? ledger.ClearFlagsWithReason(SourceDefaultCode) : 0;
        var message = SourceDefaultMessage(autoSelect);
        foreach (var e in ledger.Entries())
        {
            if (e.State != EntryState.Done || e.ErrorCode != SourceDefaultCode)
            {
                continue;
            }

            if (e.ErrorMessage != message)
            {
                e.ErrorMessage = message;
                e.Notes.Add(autoSelect
                    ? "已开播放时自动选版本（M-776），default_is_source 不再算待人工"
                    : "播放时自动选版本（M-776）已关，default_is_source 重新列进待人工");
                changed++;
            }

            if (!autoSelect && !ledger.HasFlag(e.SourcePath))
            {
                ledger.SetFlag(e.SourcePath, SourceDefaultCode, e.Hits, now);
                changed++;
            }
        }

        return changed;
    }

    private static void Fail(LedgerEntry e, string code, string message, DateTime now)
    {
        e.State = EntryState.Failed;
        e.ErrorCode = code;
        e.ErrorMessage = message;
        e.UpdatedUtc = now;
    }
}
