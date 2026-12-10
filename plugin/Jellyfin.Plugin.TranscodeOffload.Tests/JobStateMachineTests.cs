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
    [InlineData(LinkDecision.GroupedSourceDefault, EntryState.AwaitingLink, null)]
    [InlineData(LinkDecision.GroupedDefaultNotOutput, EntryState.AwaitingLink, null)]
    public void LinkOutcomes(LinkDecision d, EntryState state, string? mode)
    {
        var e = Build.Entry();
        e.State = EntryState.AwaitingLink;
        JobStateMachine.ApplyLink(e, d, Now);
        Assert.Equal(state, e.State);
        Assert.Equal(mode, e.LinkMode);
    }

    [Fact]
    public void DefaultNotOutputIsNotTheApprovedException()
    {
        var e = Build.Entry();
        e.State = EntryState.AwaitingLink;
        JobStateMachine.ApplyLink(e, LinkDecision.GroupedDefaultNotOutput, Now);
        Assert.Equal((EntryState.AwaitingLink, "default_not_output"), (e.State, e.ErrorCode));
        Assert.DoesNotContain("改名成", e.ErrorMessage);
    }

    [Fact]
    public void SourceDefaultIsReportedThenClearedOnceFixed()
    {
        var e = Build.Entry();
        e.State = EntryState.AwaitingLink;
        JobStateMachine.ApplyLink(e, LinkDecision.GroupedSourceDefault, Now);
        Assert.Equal((EntryState.AwaitingLink, "default_is_source"), (e.State, e.ErrorCode));
        Assert.DoesNotContain("改名成", e.ErrorMessage); // Owner 定了不改原片文件名，提示里不能再建议改名

        // 以后 Jellyfin 的主版本变成了成品（比如扫库重建分组），复查时自动完成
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
