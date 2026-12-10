using System.Net;
using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;
using Jellyfin.Plugin.TranscodeOffload.Core;

namespace Jellyfin.Plugin.TranscodeOffload.Tests;

/// <summary>
/// 调度服务挂起任务时仍报 state=queued，另带可选的 hold；被中止后重新排队的任务 error 里是上次中止的原因（M-747）。
/// 0.1.0.0 插件不认识 hold：必须照常按 queued 处理（台账保持已提交，不重交、不进 bad_state）。
/// </summary>
public class HoldCompatTests
{
    private static readonly DateTime Now = new(2026, 12, 11, 8, 0, 0, DateTimeKind.Utc);

    private const string HeldJob =
        "{\"id\":\"jf-0123456789abcdef-1\",\"state\":\"queued\",\"attempts\":1,\"assigned_to\":null,"
        + "\"error\":{\"code\":\"battery_low\",\"message\":\"电量 18%，中止后重新排队\",\"retryable\":true},"
        + "\"hold\":{\"reason\":\"battery_low:18%\",\"since\":\"2026-12-11T00:00:00Z\",\"stops\":2}}";

    /// <summary>0.1.0.0 插件里 RemoteJob 的样子（没有 hold 字段）。</summary>
    private sealed class RemoteJobV010
    {
        [JsonPropertyName("id")] public string Id { get; set; } = string.Empty;
        [JsonPropertyName("state")] public string State { get; set; } = string.Empty;
        [JsonPropertyName("attempts")] public int Attempts { get; set; }
        [JsonPropertyName("assigned_to")] public string? AssignedTo { get; set; }
        [JsonPropertyName("progress")] public JobProgress? Progress { get; set; }
        [JsonPropertyName("error")] public ErrorBody? Error { get; set; }
        [JsonPropertyName("result")] public JobResult? Result { get; set; }
    }

    private sealed class OneResponse : HttpMessageHandler
    {
        private readonly string _json;

        public OneResponse(string json) => _json = json;

        protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
            => Task.FromResult(new HttpResponseMessage(HttpStatusCode.OK) { Content = new StringContent(_json, Encoding.UTF8, "application/json") });
    }

    [Fact]
    public void OldPluginModelIgnoresHold()
    {
        // 0.1.0.0 的模型（同样的 ApiJson.Options）读带 hold 的任务不报错，读出来就是 queued
        var old = JsonSerializer.Deserialize<RemoteJobV010>(HeldJob, ApiJson.Options)!;
        Assert.Equal(("queued", "battery_low"), (old.State, old.Error!.Code));

        // 0.1.0.0 的状态机看到的就是一个不带 hold 的 queued 任务：仍是已提交
        var e = Build.Entry();
        JobStateMachine.ApplyRemote(e, new RemoteJob { Id = old.Id, State = old.State, Attempts = old.Attempts, Error = old.Error }, Now, 2);
        Assert.Equal(EntryState.Submitted, e.State);
        Assert.Null(e.ErrorCode);
    }

    [Fact]
    public void HoldIsReadAndKeepsTheJobSubmitted()
    {
        var remote = JsonSerializer.Deserialize<RemoteJob>(HeldJob, ApiJson.Options)!;
        Assert.NotNull(remote.Hold);
        Assert.Equal(("battery_low:18%", "2026-12-11T00:00:00Z", (int?)2), (remote.Hold!.Reason, remote.Hold.Since, remote.Hold.Stops));

        var e = Build.Entry();
        var id = e.JobId;
        JobStateMachine.ApplyRemote(e, remote, Now, 2);

        // 按 queued 处理：已提交、不进 bad_state、不记失败、不安排重交
        Assert.Equal(EntryState.Submitted, e.State);
        Assert.Equal("queued", e.RemoteState);
        Assert.Null(e.ErrorCode);
        Assert.Null(e.NextActionUtc);
        Assert.False(JobStateMachine.RetryDue(e, Now.AddDays(1)));
        Assert.Equal((1, id), (e.Attempt, e.JobId));

        // 挂起和上次中止原因记进台账，给页面显示
        Assert.Equal(("battery_low:18%", "2026-12-11T00:00:00Z", (int?)2), (e.HoldReason, e.HoldSince, e.HoldStops));
        Assert.Equal(("battery_low", "电量 18%，中止后重新排队"), (e.LastAbortCode, e.LastAbortMessage));

        // 恢复派单、开始转：挂起清掉
        JobStateMachine.ApplyRemote(e, new RemoteJob { Id = id, State = "running" }, Now.AddMinutes(5), 2);
        Assert.Equal(EntryState.Submitted, e.State);
        Assert.Null(e.HoldReason);
        Assert.Null(e.HoldStops);
        Assert.Null(e.LastAbortCode);
    }

    [Fact]
    public void HoldWithMissingFieldsIsTolerated()
    {
        var remote = JsonSerializer.Deserialize<RemoteJob>("{\"id\":\"x\",\"state\":\"queued\",\"attempts\":0,\"hold\":{}}", ApiJson.Options)!;
        var e = Build.Entry();
        JobStateMachine.ApplyRemote(e, remote, Now, 2);
        Assert.Equal(EntryState.Submitted, e.State);
        Assert.Null(e.HoldReason);
        Assert.Null(e.LastAbortCode);
    }

    [Fact]
    public async Task HttpClientReadsHeldJob()
    {
        var svc = new HttpTranscodeService(new HttpClient(new OneResponse(HeldJob)), new Uri("http://svc:8080"), () => "t0ken");
        var remote = await svc.GetJobAsync("jf-0123456789abcdef-1", CancellationToken.None);
        Assert.NotNull(remote);
        Assert.Equal(("queued", "battery_low:18%"), (remote!.State, remote.Hold?.Reason));
    }

    [Fact]
    public void HoldFieldsSurviveTheLedger()
    {
        var ledger = new JobLedger(Path.Combine(Path.GetTempPath(), "tow-hold-" + Guid.NewGuid().ToString("N"), "ledger.json"));
        var e = Build.Entry();
        JobStateMachine.ApplyRemote(e, JsonSerializer.Deserialize<RemoteJob>(HeldJob, ApiJson.Options)!, Now, 2);
        ledger.Upsert(e);

        var copy = ledger.SnapshotEntry(e.Key)!; // 和页面读的 Snapshot 同一套序列化
        Assert.Equal(("battery_low:18%", (int?)2, "battery_low"), (copy.HoldReason, copy.HoldStops, copy.LastAbortCode));
        Assert.Equal("battery_low:18%", Assert.Single(ledger.Snapshot().Entries).HoldReason);
    }

    [Fact]
    public void ResubmitClearsHold()
    {
        var e = Build.Entry();
        JobStateMachine.ApplyRemote(e, JsonSerializer.Deserialize<RemoteJob>(HeldJob, ApiJson.Options)!, Now, 2);
        JobStateMachine.PrepareResubmit(e, Now, force: true);
        Assert.Null(e.HoldReason);
        Assert.Null(e.HoldSince);
        Assert.Null(e.HoldStops);
        Assert.Null(e.LastAbortCode);
    }

    [Fact]
    public void WorkerStatusToleratesNullDeviceAndNullFields()
    {
        const string json = "{\"api_version\":\"1\",\"implementation\":\"tow-scheduler\",\"healthy\":true,\"accepting\":true,"
            + "\"health_reasons\":[],\"running\":0,\"queued\":3,\"workers\":["
            + "{\"name\":\"mi-14\",\"healthy\":true,\"accepting\":false,\"health_reasons\":[\"battery_low:55%\",\"unplugged\"],"
            + "\"last_seen_at\":\"2026-12-11T00:00:00Z\",\"device\":{\"battery_temp_c\":31.5,\"battery_level\":55,\"charging\":null,"
            + "\"cpu_temp_c\":null,\"thermal_status\":null,\"throttle\":\"none\",\"plugged\":[\"ac\"]}},"
            + "{\"name\":\"mix-2s\",\"healthy\":false,\"accepting\":false,\"health_reasons\":[\"device_unknown\"],\"last_seen_at\":null,\"device\":null},"
            + "{\"name\":\"old\",\"healthy\":false,\"accepting\":false,\"health_reasons\":[\"device_stale\"],"
            + "\"device\":{\"battery_temp_c\":null,\"battery_level\":null,\"charging\":null,\"cpu_temp_c\":null,\"thermal_status\":null,\"throttle\":\"none\",\"plugged\":null}}]}";
        var caps = JsonSerializer.Deserialize<Capabilities>(json, ApiJson.Options)!;
        Assert.Equal(3, caps.Workers!.Count);
        Assert.Equal(new[] { "ac" }, caps.Workers[0].Device!.Plugged);
        Assert.Equal(55, caps.Workers[0].Device!.BatteryLevel);
        Assert.Equal(31.5, caps.Workers[0].Device!.BatteryTempC);
        Assert.Equal(new[] { "battery_low:55%", "unplugged" }, caps.Workers[0].HealthReasons);
        Assert.Null(caps.Workers[1].Device);
        Assert.Null(caps.Workers[1].LastSeenAt);
        Assert.Null(caps.Workers[2].Device!.Plugged);
        Assert.Null(caps.Workers[2].Device!.BatteryLevel);
    }
}
