using System.Net.Mime;
using Jellyfin.Plugin.TranscodeOffload.Integration;
using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Mvc;

namespace Jellyfin.Plugin.TranscodeOffload.Api;

/// <summary>网页选版本脚本（M-776）。</summary>
[ApiController]
[Route("TranscodeOffload")]
public class WebScriptController : ControllerBase
{
    /// <summary>
    /// 脚本本身。index.html 在登录前就加载它，所以不要求登录；脚本里没有任何配置或凭据，
    /// 它调接口时用的是页面里已登录的 <c>ApiClient</c>。
    /// </summary>
    [HttpGet("web/directplay.js")]
    [AllowAnonymous]
    [ProducesResponseType(StatusCodes.Status200OK)]
    public ContentResult GetScript()
    {
        Response.Headers.CacheControl = "no-cache";
        return Content(WebScriptInjector.ReadScript(), "application/javascript; charset=utf-8");
    }

    /// <summary>
    /// 网页脚本每次改选前问的开关状态（M-776 审查 R2）：只回总开关 + 网页子开关是否都开，不含其他信息，不要求登录；
    /// 关掉开关后，已经打开的网页标签页也会停止改选。
    /// </summary>
    [HttpGet("web/status")]
    [AllowAnonymous]
    [Produces(MediaTypeNames.Application.Json)]
    [ProducesResponseType(StatusCodes.Status200OK)]
    public ActionResult<WebSwitchStatus> GetSwitch()
    {
        Response.Headers.CacheControl = "no-store";
        return new WebSwitchStatus { Enabled = DirectPlaySwitches.WebScript(Plugin.Instance?.Configuration) };
    }

    /// <summary>配置页用：File Transformation 装没装、注册成没成、开关是否生效。</summary>
    [HttpGet("WebScript")]
    [Authorize(Policy = "RequiresElevation")]
    [Produces(MediaTypeNames.Application.Json)]
    [ProducesResponseType(StatusCodes.Status200OK)]
    public ActionResult<WebScriptStatus> GetStatus()
    {
        var s = WebScriptRegistrar.Status;
        return new WebScriptStatus
        {
            FileTransformationFound = s.FileTransformationFound,
            Registered = s.Registered,
            Error = s.Error,
            Enabled = DirectPlaySwitches.WebScript(Plugin.Instance?.Configuration),
        };
    }
}

/// <summary>网页开关状态（只有一个布尔值）。</summary>
public sealed class WebSwitchStatus
{
    public bool Enabled { get; set; }
}
