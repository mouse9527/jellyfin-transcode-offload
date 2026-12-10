using System.Net;
using System.Text;
using System.Text.Json;
using Jellyfin.Plugin.TranscodeOffload.Core;

namespace Jellyfin.Plugin.TranscodeOffload.Tests;

public class HttpTranscodeServiceTests
{
    private sealed class Handler : HttpMessageHandler
    {
        private readonly Func<HttpRequestMessage, string?, HttpResponseMessage> _respond;

        public Handler(Func<HttpRequestMessage, string?, HttpResponseMessage> respond) => _respond = respond;

        public List<(HttpRequestMessage Request, string? Body)> Seen { get; } = new();

        protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
        {
            var body = request.Content is null ? null : await request.Content.ReadAsStringAsync(cancellationToken);
            Seen.Add((request, body));
            return _respond(request, body);
        }
    }

    private static HttpResponseMessage Json(HttpStatusCode status, string json)
        => new(status) { Content = new StringContent(json, Encoding.UTF8, "application/json") };

    private static HttpTranscodeService Service(Handler h, string? token = "t0ken")
        => new(new HttpClient(h), new Uri("http://svc:8080"), () => token);

    private static JobRequest Request()
    {
        var plan = TargetPlanner.Make(Build.Uhd(), new RuleSet());
        return new JobRequest
        {
            Id = "jf-0123456789abcdef-1",
            Source = new JobSource { Path = Build.MoviePath },
            Output = new JobOutput { Basename = plan.Basename },
            Target = plan.Target!,
        };
    }

    [Fact]
    public async Task SubmitSendsSourceDurationForSpaceEstimate()
    {
        // 调度服务按 时长 × 目标码率 估算成品大小、派单前查空间（M-747 C5）
        var h = new Handler((_, _) => Json(HttpStatusCode.Accepted, "{\"id\":\"jf-0123456789abcdef-1\",\"state\":\"queued\",\"attempts\":0}"));
        var request = Request();
        request.Source.DurationSeconds = 7200.5;
        await Service(h).SubmitAsync(request, CancellationToken.None);
        var (_, body) = Assert.Single(h.Seen);
        using var doc = JsonDocument.Parse(body!);
        Assert.Equal(7200.5, doc.RootElement.GetProperty("source").GetProperty("duration_s").GetDouble());
    }

    [Fact]
    public async Task SubmitSendsBearerAndSnakeCaseWithoutNulls()
    {
        var h = new Handler((_, _) => Json(HttpStatusCode.Accepted, "{\"id\":\"jf-0123456789abcdef-1\",\"state\":\"queued\",\"attempts\":0,\"extra\":1}"));
        var job = await Service(h).SubmitAsync(Request(), CancellationToken.None);
        Assert.Equal("queued", job.State);

        var (req, body) = Assert.Single(h.Seen);
        Assert.Equal(HttpMethod.Post, req.Method);
        Assert.Equal("http://svc:8080/v1/jobs", req.RequestUri!.ToString());
        Assert.Equal("Bearer t0ken", req.Headers.Authorization!.ToString());
        using var doc = JsonDocument.Parse(body!);
        var root = doc.RootElement;
        Assert.Equal(35000, root.GetProperty("target").GetProperty("video").GetProperty("bitrate_kbps").GetInt32());
        Assert.Equal("5.1", root.GetProperty("target").GetProperty("video").GetProperty("level").GetString());
        Assert.False(root.TryGetProperty("priority", out _));
        Assert.False(root.GetProperty("source").TryGetProperty("size_bytes", out _));
        Assert.False(root.GetProperty("source").TryGetProperty("duration_s", out _));
        Assert.False(root.GetProperty("output").TryGetProperty("directory", out _));
        Assert.False(root.GetProperty("target").GetProperty("subtitles").TryGetProperty("languages", out _));
        Assert.DoesNotContain("ffmpeg", body!, StringComparison.OrdinalIgnoreCase);
    }

    [Fact]
    public async Task ApiErrorsKeepCodeAndRetryable()
    {
        var h = new Handler((_, _) => Json(HttpStatusCode.ServiceUnavailable, "{\"error\":{\"code\":\"busy\",\"message\":\"所有手机都在忙\",\"retryable\":true}}"));
        var ex = await Assert.ThrowsAsync<TranscodeServiceException>(() => Service(h).SubmitAsync(Request(), CancellationToken.None));
        Assert.Equal(("busy", true, (int?)503), (ex.Code, ex.Retryable, ex.Status));

        h = new Handler((_, _) => Json(HttpStatusCode.UnprocessableEntity, "{\"error\":{\"code\":\"unsupported_target\",\"message\":\"level\",\"retryable\":false}}"));
        ex = await Assert.ThrowsAsync<TranscodeServiceException>(() => Service(h).SubmitAsync(Request(), CancellationToken.None));
        Assert.Equal(("unsupported_target", false), (ex.Code, ex.Retryable));
    }

    [Fact]
    public async Task DrainingRejectionIsRecognised()
    {
        var h = new Handler((_, _) => Json(HttpStatusCode.ServiceUnavailable, "{\"error\":{\"code\":\"draining\",\"message\":\"暂停接单\",\"retryable\":true}}"));
        var ex = await Assert.ThrowsAsync<TranscodeServiceException>(() => Service(h).SubmitAsync(Request(), CancellationToken.None));
        Assert.Equal(("draining", true, (int?)503), (ex.Code, ex.Retryable, ex.Status));
        Assert.True(ex.IsDraining);

        h = new Handler((_, _) => Json(HttpStatusCode.ServiceUnavailable, "{\"error\":{\"code\":\"busy\",\"message\":\"忙\",\"retryable\":true}}"));
        ex = await Assert.ThrowsAsync<TranscodeServiceException>(() => Service(h).SubmitAsync(Request(), CancellationToken.None));
        Assert.False(ex.IsDraining);
    }

    [Fact]
    public async Task NonJsonErrorsFallBackToStatus()
    {
        var h = new Handler((_, _) => new HttpResponseMessage(HttpStatusCode.BadGateway) { Content = new StringContent("<html>bad gateway</html>") });
        var ex = await Assert.ThrowsAsync<TranscodeServiceException>(() => Service(h).GetCapabilitiesAsync(CancellationToken.None));
        Assert.Equal(("http_502", true), (ex.Code, ex.Retryable));
    }

    [Fact]
    public async Task NotFoundIsNull()
    {
        var h = new Handler((_, _) => Json(HttpStatusCode.NotFound, "{\"error\":{\"code\":\"not_found\",\"message\":\"x\",\"retryable\":false}}"));
        Assert.Null(await Service(h).GetJobAsync("a b", CancellationToken.None));
        Assert.Null(await Service(h).CancelJobAsync("x", CancellationToken.None));
        Assert.Equal("/v1/jobs/a%20b", h.Seen[0].Request.RequestUri!.AbsolutePath);
        Assert.Equal(HttpMethod.Delete, h.Seen[1].Request.Method);
    }

    [Fact]
    public async Task MissingTokenIsNotSent()
    {
        var h = new Handler((_, _) => Json(HttpStatusCode.OK, "{}"));
        var ex = await Assert.ThrowsAsync<TranscodeServiceException>(() => Service(h, token: " ").GetCapabilitiesAsync(CancellationToken.None));
        Assert.Equal(("no_token", false), (ex.Code, ex.Retryable));
        Assert.Empty(h.Seen);
    }

    [Fact]
    public async Task ConnectionFailureIsRetryable()
    {
        var h = new Handler((_, _) => throw new HttpRequestException("connection refused"));
        var ex = await Assert.ThrowsAsync<TranscodeServiceException>(() => Service(h).GetJobAsync("x", CancellationToken.None));
        Assert.Equal(("unreachable", true), (ex.Code, ex.Retryable));
    }

    [Fact]
    public async Task GarbageBodyIsBadResponse()
    {
        var h = new Handler((_, _) => Json(HttpStatusCode.OK, "not json"));
        var ex = await Assert.ThrowsAsync<TranscodeServiceException>(() => Service(h).GetJobAsync("x", CancellationToken.None));
        Assert.Equal("bad_response", ex.Code);
    }
}
