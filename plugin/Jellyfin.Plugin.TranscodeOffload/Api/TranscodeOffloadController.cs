using System;
using System.Collections.Generic;
using System.Net.Mime;
using System.Threading;
using System.Threading.Tasks;
using Jellyfin.Plugin.TranscodeOffload.Core;
using Jellyfin.Plugin.TranscodeOffload.Integration;
using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Mvc;

namespace Jellyfin.Plugin.TranscodeOffload.Api;

/// <summary>队列页面用的接口，只给管理员。</summary>
[ApiController]
[Authorize(Policy = "RequiresElevation")]
[Route("TranscodeOffload")]
[Produces(MediaTypeNames.Application.Json)]
public class TranscodeOffloadController : ControllerBase
{
    private readonly OffloadEngine _engine;

    public TranscodeOffloadController(OffloadEngine engine)
    {
        _engine = engine;
    }

    [HttpGet("Jobs")]
    [ProducesResponseType(StatusCodes.Status200OK)]
    public ActionResult<LedgerData> GetJobs() => Ok(_engine.Snapshot());

    [HttpGet("Service")]
    [ProducesResponseType(StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status502BadGateway)]
    public async Task<ActionResult> GetService(CancellationToken ct)
    {
        try
        {
            return Ok(await _engine.CreateService().GetCapabilitiesAsync(ct).ConfigureAwait(false));
        }
        catch (TranscodeServiceException ex)
        {
            return StatusCode(StatusCodes.Status502BadGateway, new ErrorEnvelope { Error = new ErrorBody { Code = ex.Code, Message = ex.Message, Retryable = ex.Retryable } });
        }
    }

    /// <summary>插件做过的版本链接逐条核对（停用 / 卸载前后用）。</summary>
    [HttpGet("Links")]
    [ProducesResponseType(StatusCodes.Status200OK)]
    public async Task<ActionResult<List<LinkAuditRow>>> GetLinks(CancellationToken ct)
        => Ok(await _engine.AuditLinksAsync(ct).ConfigureAwait(false));

    /// <summary>停用 / 卸载前用：关掉插件并撤销它做过的全部版本链接（含做了一半的），返回撤销后的核对结果。</summary>
    [HttpPost("Links/UnlinkAll")]
    [ProducesResponseType(StatusCodes.Status200OK)]
    public async Task<ActionResult<List<LinkAuditRow>>> UnlinkAll(CancellationToken ct)
        => Ok(await _engine.UnlinkAllAsync(ct).ConfigureAwait(false));

    [HttpPost("Sweep")]
    [ProducesResponseType(StatusCodes.Status202Accepted)]
    public ActionResult Sweep()
    {
        // 扫全库要一会儿，后台跑；页面轮询 Jobs 看结果
        _ = Task.Run(() => _engine.SweepAsync(null, CancellationToken.None));
        return Accepted();
    }

    /// <summary>重试失败 / 取消的条目。插件总开关关着（含等锁期间被关掉）时回 409 code=disabled，不提交、不改台账。</summary>
    [HttpPost("Jobs/{key}/Retry")]
    [ProducesResponseType(StatusCodes.Status204NoContent)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    [ProducesResponseType(StatusCodes.Status409Conflict)]
    public async Task<ActionResult> Retry([FromRoute] string key, CancellationToken ct)
    {
        var r = await _engine.RetryAsync(key, ct).ConfigureAwait(false);
        if (r == RetryResult.Disabled)
        {
            return Conflict(Envelope(OffloadEngine.DisabledCode, OffloadEngine.DisabledMessage, false));
        }

        return r == RetryResult.Retried ? NoContent() : NotFound();
    }

    /// <summary>
    /// 立即按规则评估并提交指定的一部片（和扫描同一套判断和台账流程），不受每轮提交上限 MaxSubmitPerRun 限制。
    /// 200：台账行（已提交；或同名成品已在、改为校验）。404：没有这个条目。
    /// 409：插件总开关关着（code=disabled），或台账里已经有这部片（code=already_in_ledger，失败 / 取消的用重试）。
    /// 422：按规则不转（code 为原因：not_needed、source_too_new、has_playable_version、no_stream_info…）。
    /// </summary>
    [HttpPost("Items/{itemId}/Submit")]
    [ProducesResponseType(StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    [ProducesResponseType(StatusCodes.Status409Conflict)]
    [ProducesResponseType(StatusCodes.Status422UnprocessableEntity)]
    public async Task<ActionResult> SubmitItem([FromRoute] Guid itemId, CancellationToken ct)
    {
        var r = await _engine.SubmitItemAsync(itemId, ct).ConfigureAwait(false);
        var error = Envelope(r.Code ?? "internal", r.Message ?? string.Empty, string.Equals(r.Code, "source_too_new", StringComparison.Ordinal));
        switch (r.Status)
        {
            case SubmitItemStatus.Submitted:
            case SubmitItemStatus.OutputExists:
                return Ok(r.Entry);
            case SubmitItemStatus.NotFound:
                return NotFound(error);
            case SubmitItemStatus.Disabled:
            case SubmitItemStatus.InLedger:
                return Conflict(error);
            default:
                return UnprocessableEntity(error);
        }
    }

    private static ErrorEnvelope Envelope(string code, string message, bool retryable)
        => new() { Error = new ErrorBody { Code = code, Message = message, Retryable = retryable } };

    [HttpPost("Jobs/{key}/Cancel")]
    [ProducesResponseType(StatusCodes.Status204NoContent)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    [ProducesResponseType(StatusCodes.Status502BadGateway)]
    public async Task<ActionResult> Cancel([FromRoute] string key, CancellationToken ct)
    {
        try
        {
            return await _engine.CancelAsync(key, ct).ConfigureAwait(false) ? NoContent() : NotFound();
        }
        catch (TranscodeServiceException ex)
        {
            // 转码服务没收到取消：台账不动，任务还在跑，页面提示稍后再点
            return StatusCode(StatusCodes.Status502BadGateway, new ErrorEnvelope { Error = new ErrorBody { Code = ex.Code, Message = ex.Message, Retryable = ex.Retryable } });
        }
    }
}
