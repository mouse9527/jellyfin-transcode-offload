using Jellyfin.Plugin.TranscodeOffload.Core;

namespace Jellyfin.Plugin.TranscodeOffload.Tests;

/// <summary>
/// 插件的 HTTP 客户端对真实的接口 v1 服务（python/fake_backend.py，按 api/openapi.json 校验请求）跑一遍。
/// CI 先起假后端并设置 TOW_FAKE_URL / TOW_FAKE_TOKEN；本地没设置时跳过（CI 里没设置算失败）。
/// </summary>
public class FakeBackendContractTests
{
    private static readonly string? Url = Environment.GetEnvironmentVariable("TOW_FAKE_URL");
    private static readonly string Token = Environment.GetEnvironmentVariable("TOW_FAKE_TOKEN") ?? "fake-token";

    private static bool Available()
    {
        if (!string.IsNullOrEmpty(Url))
        {
            return true;
        }

        Assert.True(string.IsNullOrEmpty(Environment.GetEnvironmentVariable("CI")), "CI 里必须设置 TOW_FAKE_URL");
        return false;
    }

    private static HttpTranscodeService Service(string? token = null)
        => new(new HttpClient { Timeout = TimeSpan.FromSeconds(10) }, new Uri(Url!), () => token ?? Token);

    private static (LedgerEntry Entry, JobRequest Request) Plan(string tag, MediaFacts? facts = null)
    {
        facts ??= Build.Uhd(level: 156);
        var plan = TargetPlanner.Make(facts, new RuleSet());
        var e = Build.Entry();
        e.Key = JobLedger.KeyFor(facts.Path + "#" + tag + Guid.NewGuid().ToString("N"), plan.Label);
        e.JobId = JobLedger.JobIdFor(e.Key, 1);
        e.Target = plan.Target!;
        var req = new JobRequest
        {
            Id = e.JobId,
            Source = new JobSource { Path = facts.Path, SizeBytes = facts.SizeBytes },
            Output = new JobOutput { Basename = plan.Basename + (tag == "slow" ? " slow" : string.Empty) },
            Target = plan.Target!,
            Priority = 10,
        };
        return (e, req);
    }

    [Fact]
    public async Task CapabilitiesDeserialize()
    {
        if (!Available())
        {
            return;
        }

        var caps = await Service().GetCapabilitiesAsync(CancellationToken.None);
        Assert.Equal("1", caps.ApiVersion);
        Assert.Contains(caps.Video, v => v.Codec == "hevc");
    }

    [Fact]
    public async Task PlannedRequestIsAcceptedAndRunsThroughTheStateMachine()
    {
        if (!Available())
        {
            return;
        }

        var (e, req) = Plan("ok");
        var svc = Service();
        var job = await svc.SubmitAsync(req, CancellationToken.None);
        JobStateMachine.ApplyRemote(e, job, DateTime.UtcNow, 2);
        Assert.Equal(EntryState.Submitted, e.State);

        // 幂等：同一份请求再交一次拿到同一个任务
        var again = await svc.SubmitAsync(req, CancellationToken.None);
        Assert.Equal(job.Id, again.Id);

        var deadline = DateTime.UtcNow.AddSeconds(20);
        while (e.State == EntryState.Submitted && DateTime.UtcNow < deadline)
        {
            await Task.Delay(200);
            var remote = await svc.GetJobAsync(req.Id, CancellationToken.None);
            Assert.NotNull(remote);
            JobStateMachine.ApplyRemote(e, remote!, DateTime.UtcNow, 2);
        }

        Assert.Equal(EntryState.Verifying, e.State);
        Assert.EndsWith("/" + req.Output.Basename + ".mp4", e.OutputPath, StringComparison.Ordinal);
    }

    [Fact]
    public async Task ChangedRequestWithSameIdConflicts()
    {
        if (!Available())
        {
            return;
        }

        var (_, req) = Plan("conflict");
        var svc = Service();
        await svc.SubmitAsync(req, CancellationToken.None);
        req.Target.Video.BitrateKbps -= 1;
        var ex = await Assert.ThrowsAsync<TranscodeServiceException>(() => svc.SubmitAsync(req, CancellationToken.None));
        Assert.Equal(("id_conflict", 409), (ex.Code, ex.Status ?? 0));
        Assert.False(ex.Retryable);
    }

    [Fact]
    public async Task TargetBeyondCapabilitiesIsRejected()
    {
        if (!Available())
        {
            return;
        }

        var (e, req) = Plan("beyond");
        req.Target.Video.Level = "6.2";
        var ex = await Assert.ThrowsAsync<TranscodeServiceException>(() => Service().SubmitAsync(req, CancellationToken.None));
        Assert.Equal("unsupported_target", ex.Code);
        JobStateMachine.ApplySubmitError(e, ex.Code, ex.Message, ex.Retryable, DateTime.UtcNow);
        Assert.Equal(EntryState.Failed, e.State);
    }

    [Fact]
    public async Task WrongTokenIsUnauthorized()
    {
        if (!Available())
        {
            return;
        }

        var ex = await Assert.ThrowsAsync<TranscodeServiceException>(() => Service("wrong").GetCapabilitiesAsync(CancellationToken.None));
        Assert.Equal(("unauthorized", 401), (ex.Code, ex.Status ?? 0));
    }

    [Fact]
    public async Task CancelAndUnknownJob()
    {
        if (!Available())
        {
            return;
        }

        var (e, req) = Plan("slow");
        var svc = Service();
        await svc.SubmitAsync(req, CancellationToken.None);
        e.CancelRequested = true;
        var cancelled = await svc.CancelJobAsync(req.Id, CancellationToken.None);
        JobStateMachine.ApplyRemote(e, cancelled!, DateTime.UtcNow, 2);
        Assert.Equal(EntryState.Cancelled, e.State);

        Assert.Null(await svc.GetJobAsync("no-such-job-" + Guid.NewGuid().ToString("N")[..6], CancellationToken.None));
    }
}
