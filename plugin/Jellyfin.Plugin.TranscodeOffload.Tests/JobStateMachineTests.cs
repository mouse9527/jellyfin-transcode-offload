using Jellyfin.Plugin.TranscodeOffload.Core;

namespace Jellyfin.Plugin.TranscodeOffload.Tests;

public class JobStateMachineTests
{
    private static readonly DateTime Now = new(2026, 12, 10, 8, 0, 0, DateTimeKind.Utc);

    private static RemoteJob Remote(string state, ErrorBody? error = null, JobResult? result = null)
        => new() { Id = "x", State = state, Error = error, Result = result, Progress = new JobProgress { Percent = 42.5, Speed = 1.7, EtaSeconds = 600 }, AssignedTo = "mouse-mi-14" };

    [Fact]
    public void RunningKeepsSubmittedAndRecordsProgress()
    {
        var e = Build.Entry();
        JobStateMachine.ApplyRemote(e, Remote("running"), Now, 2);
        Assert.Equal(EntryState.Submitted, e.State);
        Assert.Equal("running", e.RemoteState);
        Assert.Equal(42.5, e.Percent);
        Assert.Equal("mouse-mi-14", e.AssignedTo);
    }

    [Fact]
    public void RecordsThermalAndUploadProgressAndClearsWhenAbsent()
    {
        var e = Build.Entry();
        var remote = Remote("verifying");
        remote.Progress = new JobProgress { Percent = 100, Phase = "uploading", Throttle = "paused", PausedSeconds = 120, UploadPercent = 37.5 };
        JobStateMachine.ApplyRemote(e, remote, Now, 2);
        Assert.Equal(EntryState.Submitted, e.State);
        Assert.Equal("uploading", e.Phase);
        Assert.Equal("paused", e.Throttle);
        Assert.Equal(120.0, e.PausedSeconds);
        Assert.Equal(37.5, e.UploadPercent);

        JobStateMachine.ApplyRemote(e, Remote("running"), Now, 2);
        Assert.Null(e.Phase);
        Assert.Null(e.UploadPercent);
    }

    [Fact]
    public void SucceededGoesToVerifyingWithNotes()
    {
        var e = Build.Entry();
        var result = new JobResult
        {
            Path = e.ExpectedOutputPath,
            Sidecars = { new Sidecar { Path = "/m/x/流浪地球2 (2023) - 2160p HEVC HDR10.chi.srt" } },
            SkippedSubtitles = { new SkippedSubtitle { Codec = "hdmv_pgs_subtitle", Language = "chi", Reason = "graphic_no_ocr" } },
        };
        JobStateMachine.ApplyRemote(e, Remote("succeeded", result: result), Now, 2);
        Assert.Equal(EntryState.Verifying, e.State);
        Assert.Equal(e.ExpectedOutputPath, e.OutputPath);
        Assert.Equal(2, e.Notes.Count);
    }

    [Fact]
    public void SucceededWithoutResultFails()
    {
        var e = Build.Entry();
        JobStateMachine.ApplyRemote(e, Remote("succeeded"), Now, 2);
        Assert.Equal((EntryState.Failed, "bad_result"), (e.State, e.ErrorCode));
    }

    [Fact]
    public void RetryableFailureWaitsThenGivesUpAtMaxAttempts()
    {
        var e = Build.Entry();
        JobStateMachine.ApplyRemote(e, Remote("failed", new ErrorBody { Code = "thermal", Message = "hot", Retryable = true }), Now, 2);
        Assert.Equal(EntryState.RetryWait, e.State);
        Assert.Equal(Now + JobStateMachine.RetryBackoff, e.NextActionUtc);
        Assert.False(JobStateMachine.RetryDue(e, Now));
        Assert.True(JobStateMachine.RetryDue(e, Now.AddHours(2)));

        JobStateMachine.PrepareResubmit(e, Now.AddHours(2));
        Assert.Equal((2, JobLedger.JobIdFor(e.Key, 2), EntryState.Submitted), (e.Attempt, e.JobId, e.State));

        JobStateMachine.ApplyRemote(e, Remote("failed", new ErrorBody { Code = "thermal", Message = "hot", Retryable = true }), Now, 2);
        Assert.Equal(EntryState.Failed, e.State);
        Assert.Null(e.NextActionUtc);
    }

    [Fact]
    public void NonRetryableFailureFailsImmediately()
    {
        var e = Build.Entry();
        JobStateMachine.ApplyRemote(e, Remote("failed", new ErrorBody { Code = "source_changed", Message = "x", Retryable = false }), Now, 5);
        Assert.Equal((EntryState.Failed, "source_changed"), (e.State, e.ErrorCode));
    }

    [Fact]
    public void CancelledIsFinalOnlyWhenWeAskedForIt()
    {
        var e = Build.Entry();
        e.CancelRequested = true;
        JobStateMachine.ApplyRemote(e, Remote("cancelled"), Now, 2);
        Assert.Equal(EntryState.Cancelled, e.State);

        e = Build.Entry();
        JobStateMachine.ApplyRemote(e, Remote("cancelled"), Now, 2);
        Assert.Equal((EntryState.RetryWait, "cancelled_remote"), (e.State, e.ErrorCode));
    }

    [Fact]
    public void UnknownRemoteStateIsRetryableFailure()
    {
        var e = Build.Entry();
        JobStateMachine.ApplyRemote(e, Remote("exploded"), Now, 2);
        Assert.Equal((EntryState.RetryWait, "bad_state"), (e.State, e.ErrorCode));
    }

    [Fact]
    public void MissingRemoteJobIsRetryable()
    {
        var e = Build.Entry();
        JobStateMachine.ApplyMissing(e, Now, 2);
        Assert.Equal((EntryState.RetryWait, "remote_missing"), (e.State, e.ErrorCode));
    }

    [Fact]
    public void DrainingRejectionIsNotAFailure()
    {
        var e = Build.Entry();
        var id = e.JobId;
        JobStateMachine.ApplySubmitError(e, JobStateMachine.DrainingCode, "暂停接单", true, Now);
        Assert.Equal(EntryState.RetryWait, e.State);
        Assert.Null(e.ErrorCode);
        Assert.Null(e.ErrorMessage);
        Assert.Equal(JobStateMachine.ServiceDrainingReason, e.WaitReason);
        Assert.True(e.ResubmitSameId);
        Assert.Equal(Now + JobStateMachine.SubmitRetryBackoff, e.NextActionUtc);

        // drain 期间反复被拒：次数和 id 都不变，一直是等重试
        for (var i = 1; i <= 5; i++)
        {
            var t = Now.AddMinutes(11 * i);
            Assert.True(JobStateMachine.RetryDue(e, t));
            JobStateMachine.PrepareResubmit(e, t);
            Assert.Null(e.WaitReason);
            JobStateMachine.ApplySubmitError(e, JobStateMachine.DrainingCode, "暂停接单", true, t);
            Assert.Equal(EntryState.RetryWait, e.State);
        }

        Assert.Equal((1, id), (e.Attempt, e.JobId));
        Assert.Null(e.ErrorCode);

        // 恢复接单后交上：等待原因清掉
        JobStateMachine.PrepareResubmit(e, Now.AddHours(2));
        JobStateMachine.ApplyRemote(e, Remote("queued"), Now.AddHours(2), 2);
        Assert.Equal(EntryState.Submitted, e.State);
        Assert.Null(e.WaitReason);
        Assert.Equal((1, id), (e.Attempt, e.JobId));
    }

    [Fact]
    public void DrainingAfterARealFailureKeepsTheNewIdAndTheOldError()
    {
        var e = Build.Entry();
        JobStateMachine.ApplyRemote(e, Remote("failed", new ErrorBody { Code = "thermal", Message = "过热", Retryable = true }), Now, 3);
        Assert.Equal(EntryState.RetryWait, e.State);
        JobStateMachine.PrepareResubmit(e, Now.AddHours(2)); // 真失败后换新 id
        var newId = e.JobId;
        Assert.Equal(2, e.Attempt);

        JobStateMachine.ApplyServiceDraining(e, Now.AddHours(2));
        Assert.Equal(EntryState.RetryWait, e.State);
        Assert.Equal("thermal", e.ErrorCode); // 之前的失败信息不动，也不新记一条

        JobStateMachine.PrepareResubmit(e, Now.AddHours(3));
        Assert.Equal((2, newId), (e.Attempt, e.JobId)); // 新 id 服务端没收下，重交还用它
    }

    [Fact]
    public void OnlyRetryableDrainingCodeCountsAsDraining()
    {
        var e = Build.Entry();
        JobStateMachine.ApplySubmitError(e, "busy", "忙", true, Now);
        Assert.Null(e.WaitReason);
        Assert.Equal("busy", e.ErrorCode);

        e = Build.Entry();
        JobStateMachine.ApplySubmitError(e, JobStateMachine.DrainingCode, "坏实现", false, Now);
        Assert.Equal(EntryState.Failed, e.State);
        Assert.Null(e.WaitReason);
    }

    [Fact]
    public void SubmitErrorRetriesWithSameIdWithoutCountingAnAttempt()
    {
        var e = Build.Entry();
        var id = e.JobId;
        JobStateMachine.ApplySubmitError(e, "unreachable", "down", true, Now);
        Assert.Equal(EntryState.RetryWait, e.State);
        Assert.Equal(Now + JobStateMachine.SubmitRetryBackoff, e.NextActionUtc);
        JobStateMachine.PrepareResubmit(e, Now.AddMinutes(11));
        Assert.Equal((1, id), (e.Attempt, e.JobId));

        JobStateMachine.ApplySubmitError(e, "unsupported_target", "no", false, Now);
        Assert.Equal(EntryState.Failed, e.State);
    }

    [Fact]
    public void ForcedResubmitAlwaysUsesNewId()
    {
        var e = Build.Entry();
        e.State = EntryState.Failed;
        e.ResubmitSameId = true;
        JobStateMachine.PrepareResubmit(e, Now, force: true);
        Assert.Equal(2, e.Attempt);
        Assert.EndsWith("-2", e.JobId, StringComparison.Ordinal);
        Assert.False(e.ResubmitSameId);
    }

    [Fact]
    public void VerifyRetriesUnreadableOutputThenFails()
    {
        var e = Build.Entry();
        e.State = EntryState.Verifying;
        for (var i = 1; i < JobStateMachine.MaxVerifyFailures; i++)
        {
            JobStateMachine.ApplyVerify(e, null, Now);
            Assert.Equal(EntryState.Verifying, e.State);
        }

        JobStateMachine.ApplyVerify(e, null, Now);
        Assert.Equal((EntryState.Failed, "verify_unreadable"), (e.State, e.ErrorCode));
    }

    [Fact]
    public void VerifyPassAndFail()
    {
        var e = Build.Entry();
        e.State = EntryState.Verifying;
        JobStateMachine.ApplyVerify(e, Array.Empty<string>(), Now);
        Assert.Equal(EntryState.AwaitingLink, e.State);
        Assert.Equal(Now, e.VerifiedUtc);

        e.State = EntryState.Verifying;
        JobStateMachine.ApplyVerify(e, new[] { "level 5.2，上限 5.1" }, Now);
        Assert.Equal((EntryState.Failed, "verify_failed"), (e.State, e.ErrorCode));
    }

    [Theory]
    [InlineData(LinkDecision.Wait, EntryState.AwaitingLink, null)]
    [InlineData(LinkDecision.AlreadyGrouped, EntryState.Done, "jellyfin")]
    [InlineData(LinkDecision.LinkOutputPrimary, EntryState.Done, "output_primary")]
    [InlineData(LinkDecision.LinkSourcePrimary, EntryState.Done, "source_primary")]
    [InlineData(LinkDecision.SourceMissing, EntryState.Failed, null)]
    [InlineData(LinkDecision.Conflict, EntryState.Failed, null)]
    [InlineData(LinkDecision.GroupedSourceDefault, EntryState.Done, "jellyfin")]
    public void LinkOutcomes(LinkDecision d, EntryState state, string? mode)
    {
        var e = Build.Entry();
        e.State = EntryState.AwaitingLink;
        JobStateMachine.ApplyLink(e, d, Now);
        Assert.Equal(state, e.State);
        Assert.Equal(mode, e.LinkMode);
    }

    [Fact]
    public void RequeuedAfterAbortDropsTheStaleProgress()
    {
        // M-811：中止后重新排队不续转；调度服务排队时还带着上次那一刻的进度（5.6%），插件不能照抄
        var e = Build.Entry();
        JobStateMachine.ApplyRemote(e, Remote("running"), Now, 2);
        Assert.Equal(42.5, e.Percent);

        var requeued = Remote("queued", new ErrorBody { Code = "thermal", Message = "CPU 88℃", Retryable = true });
        requeued.Progress = new JobProgress { Percent = 5.6, Speed = 1.1, EtaSeconds = 2700, Throttle = "reduced", PausedSeconds = 30 };
        requeued.AssignedTo = null;
        JobStateMachine.ApplyRemote(e, requeued, Now.AddMinutes(3), 2);

        Assert.Equal((EntryState.Submitted, "queued"), (e.State, e.RemoteState));
        Assert.Null(e.Percent);
        Assert.Null(e.Speed);
        Assert.Null(e.EtaSeconds);
        Assert.Null(e.Throttle);
        Assert.Null(e.PausedSeconds);
        Assert.Null(e.UploadPercent);
        Assert.Null(e.Phase);
        Assert.Equal(("thermal", "CPU 88℃"), (e.LastAbortCode, e.LastAbortMessage));
        Assert.Null(e.ErrorCode);

        // 重派后从 0% 重新开始报
        var again = Remote("running", new ErrorBody { Code = "thermal", Message = "CPU 88℃", Retryable = true });
        again.Progress = new JobProgress { Percent = 0.4 };
        JobStateMachine.ApplyRemote(e, again, Now.AddMinutes(5), 2);
        Assert.Equal(0.4, e.Percent);
    }

    [Fact]
    public void SourceDefaultHintSaysNoManualPickWhenAutoSelectIsOn()
    {
        // M-811：开着播放时自动选版本（M-776）时，备注说明按开关不算待人工，但不能承诺一定会自动换（取决于客户端和子开关）
        var e = Build.Entry();
        e.State = EntryState.AwaitingLink;
        JobStateMachine.ApplyLink(e, LinkDecision.GroupedSourceDefault, Now, autoSelect: true);
        Assert.Equal((EntryState.Done, "default_is_source", "jellyfin"), (e.State, e.ErrorCode, e.LinkMode));
        Assert.Equal(JobStateMachine.SourceDefaultAutoSelectHint, e.ErrorMessage);
        Assert.Contains("取决于客户端和当前开着的子开关", e.ErrorMessage, StringComparison.Ordinal);
        Assert.DoesNotContain("不用手动选", e.ErrorMessage, StringComparison.Ordinal);

        var off = Build.Entry();
        off.State = EntryState.AwaitingLink;
        JobStateMachine.ApplyLink(off, LinkDecision.GroupedSourceDefault, Now);
        Assert.Equal(JobStateMachine.SourceDefaultHint, off.ErrorMessage);
    }

    [Fact]
    public void SourceDefaultIsReportedThenClearedOnceFixed()
    {
        var e = Build.Entry();
        e.State = EntryState.AwaitingLink;
        JobStateMachine.ApplyLink(e, LinkDecision.GroupedSourceDefault, Now);
        // Owner 已接受：算完成，只留标记
        Assert.Equal((EntryState.Done, "default_is_source", "jellyfin"), (e.State, e.ErrorCode, e.LinkMode));
        Assert.DoesNotContain("改名成", e.ErrorMessage); // Owner 定了不改原片文件名，提示里不能再建议改名

        // 以后 Jellyfin 的主版本变成了成品（比如扫库重建分组），对账时清掉标记
        JobStateMachine.ApplyLink(e, LinkDecision.AlreadyGrouped, Now);
        Assert.Equal(EntryState.Done, e.State);
        Assert.Null(e.ErrorCode);
        Assert.Equal("jellyfin", e.LinkMode);
    }

    [Fact]
    public void AlreadyGroupedKeepsAnEarlierLinkMode()
    {
        // 对账：之前我们挂成 output_primary，后来再查时已在同组 → 保留原来的方式
        var e = Build.Entry();
        e.State = EntryState.AwaitingLink;
        e.LinkMode = "output_primary";
        JobStateMachine.ApplyLink(e, LinkDecision.AlreadyGrouped, Now);
        Assert.Equal("output_primary", e.LinkMode);
    }
}
