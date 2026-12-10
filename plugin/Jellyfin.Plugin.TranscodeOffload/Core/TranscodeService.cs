using System;
using System.Net;
using System.Net.Http;
using System.Net.Http.Headers;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;

namespace Jellyfin.Plugin.TranscodeOffload.Core;

public sealed class TranscodeServiceException : Exception
{
    public TranscodeServiceException(int? status, string code, string message, bool retryable)
        : base(message)
    {
        Status = status;
        Code = code;
        Retryable = retryable;
    }

    public int? Status { get; }
    public string Code { get; }
    public bool Retryable { get; }

    /// <summary>转码服务暂停接单（调度服务的 drain，503 draining）：稍后用同一个 id 重交，不算失败。</summary>
    public bool IsDraining => Status == 503 && string.Equals(Code, JobStateMachine.DrainingCode, StringComparison.Ordinal);
}

/// <summary>插件只依赖这个接口（多态：我们的实现是 k8s 调度服务 + 小米 14，以后可换 GPU 节点等）。</summary>
public interface ITranscodeService
{
    Task<Capabilities> GetCapabilitiesAsync(CancellationToken ct);

    Task<RemoteJob> SubmitAsync(JobRequest request, CancellationToken ct);

    /// <summary>404 返回 null。</summary>
    Task<RemoteJob?> GetJobAsync(string id, CancellationToken ct);

    /// <summary>404 返回 null。</summary>
    Task<RemoteJob?> CancelJobAsync(string id, CancellationToken ct);
}

public sealed class HttpTranscodeService : ITranscodeService
{
    private readonly HttpClient _http;
    private readonly Uri _base;
    private readonly Func<string?> _token;

    public HttpTranscodeService(HttpClient http, Uri baseUri, Func<string?> token)
    {
        _http = http;
        _base = baseUri.AbsoluteUri.EndsWith('/') ? baseUri : new Uri(baseUri.AbsoluteUri + "/");
        _token = token;
    }

    public async Task<Capabilities> GetCapabilitiesAsync(CancellationToken ct)
    {
        var (status, body) = await SendAsync(HttpMethod.Get, "v1/capabilities", null, ct).ConfigureAwait(false);
        if (status != 200)
        {
            throw ErrorFrom(status, body);
        }

        return Deserialize<Capabilities>(status, body);
    }

    public async Task<RemoteJob> SubmitAsync(JobRequest request, CancellationToken ct)
    {
        var (status, body) = await SendAsync(HttpMethod.Post, "v1/jobs", request, ct).ConfigureAwait(false);
        if (status == 400 && request.Source.DurationSeconds is not null)
        {
            // 片长（source.duration_s）只是 0.2.0.0 加的估空间提示。回退到旧版调度服务时，它的 schema 不认识这个字段，
            // 校验不过回 400、不入库：去掉片长、用同一个 id 再交一次，旧版照常接。新版回 400 是别的原因，再交一次也还是 400
            var plain = new JobRequest
            {
                Id = request.Id,
                Source = new JobSource { Path = request.Source.Path, SizeBytes = request.Source.SizeBytes },
                Output = request.Output,
                Target = request.Target,
                Priority = request.Priority,
            };
            (status, body) = await SendAsync(HttpMethod.Post, "v1/jobs", plain, ct).ConfigureAwait(false);
        }

        if (status != 200 && status != 202)
        {
            throw ErrorFrom(status, body);
        }

        return Deserialize<RemoteJob>(status, body);
    }

    public async Task<RemoteJob?> GetJobAsync(string id, CancellationToken ct)
    {
        var (status, body) = await SendAsync(HttpMethod.Get, "v1/jobs/" + Uri.EscapeDataString(id), null, ct).ConfigureAwait(false);
        if (status == 404)
        {
            return null;
        }

        if (status != 200)
        {
            throw ErrorFrom(status, body);
        }

        return Deserialize<RemoteJob>(status, body);
    }

    public async Task<RemoteJob?> CancelJobAsync(string id, CancellationToken ct)
    {
        var (status, body) = await SendAsync(HttpMethod.Delete, "v1/jobs/" + Uri.EscapeDataString(id), null, ct).ConfigureAwait(false);
        if (status == 404)
        {
            return null;
        }

        if (status != 200)
        {
            throw ErrorFrom(status, body);
        }

        return Deserialize<RemoteJob>(status, body);
    }

    private async Task<(int Status, string Body)> SendAsync(HttpMethod method, string path, object? payload, CancellationToken ct)
    {
        var token = _token();
        if (string.IsNullOrWhiteSpace(token))
        {
            throw new TranscodeServiceException(null, "no_token", "没有配置转码服务的令牌（环境变量或令牌文件）", false);
        }

        using var req = new HttpRequestMessage(method, new Uri(_base, path));
        req.Headers.Authorization = new AuthenticationHeaderValue("Bearer", token.Trim());
        if (payload is not null)
        {
            req.Content = new StringContent(JsonSerializer.Serialize(payload, payload.GetType(), ApiJson.Options), Encoding.UTF8, "application/json");
        }

        try
        {
            using var resp = await _http.SendAsync(req, ct).ConfigureAwait(false);
            var text = await resp.Content.ReadAsStringAsync(ct).ConfigureAwait(false);
            return ((int)resp.StatusCode, text);
        }
        catch (HttpRequestException e)
        {
            throw new TranscodeServiceException(null, "unreachable", "连不上转码服务：" + e.Message, true);
        }
        catch (TaskCanceledException e) when (!ct.IsCancellationRequested)
        {
            throw new TranscodeServiceException(null, "unreachable", "转码服务超时：" + e.Message, true);
        }
    }

    private static T Deserialize<T>(int status, string body)
    {
        try
        {
            return JsonSerializer.Deserialize<T>(body, ApiJson.Options)
                   ?? throw new TranscodeServiceException(status, "bad_response", "转码服务返回空内容", true);
        }
        catch (JsonException e)
        {
            throw new TranscodeServiceException(status, "bad_response", "转码服务返回的不是合法 JSON：" + e.Message, true);
        }
    }

    internal static TranscodeServiceException ErrorFrom(int status, string body)
    {
        ErrorBody? err = null;
        try
        {
            err = JsonSerializer.Deserialize<ErrorEnvelope>(body, ApiJson.Options)?.Error;
        }
        catch (JsonException)
        {
        }

        var retryable = err?.Retryable ?? (status >= 500 || status == (int)HttpStatusCode.TooManyRequests);
        return new TranscodeServiceException(status, err?.Code ?? "http_" + status, err?.Message ?? ("HTTP " + status), retryable);
    }
}
