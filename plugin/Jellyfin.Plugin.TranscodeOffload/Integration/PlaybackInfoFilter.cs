using System;
using System.Linq;
using System.Threading.Tasks;
using Jellyfin.Plugin.TranscodeOffload.Configuration;
using Jellyfin.Plugin.TranscodeOffload.Core;
using MediaBrowser.Model.Dto;
using MediaBrowser.Model.MediaInfo;
using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.Mvc.Abstractions;
using Microsoft.AspNetCore.Mvc.Controllers;
using Microsoft.AspNetCore.Mvc.Filters;
using Microsoft.Extensions.Logging;

namespace Jellyfin.Plugin.TranscodeOffload.Integration;

/// <summary>
/// 全局 MVC 动作过滤器（M-776）：只拦 <c>POST /Items/{itemId}/PlaybackInfo</c>（12.4 <c>MediaInfoController.GetPostedPlaybackInfo</c>），
/// 在 Jellyfin 按 DeviceProfile 算完每个版本能不能直放、排好序之后，用 <see cref="DirectPlayOrder"/> 把能直放的版本调到第一位。
/// 只对不带 <c>MediaSourceId</c>、取返回列表第一个版本的客户端有用（Android TV：<c>JellyfinMediaStreamResolver.kt</c>）；
/// Jellyfin Web 12.4 详情页播放总带 <c>MediaSourceId</c>，且会优先选被点条目自己的版本（<c>playbackmanager.js:508-543</c>），
/// 网页端由注入脚本（<see cref="WebScriptInjector"/>）负责。
/// <para>只在这些条件都满足时动手：总开关 <see cref="PluginConfiguration.PreferDirectPlayVersion"/> 和子开关
/// <see cref="PluginConfiguration.PreferDirectPlayServerReorder"/> 都开着；请求没带 <c>MediaSourceId</c>
/// （带了就是用户手选，Jellyfin 也只返回这一个版本）；请求体带了 DeviceProfile；没要求自动打开直播流；返回没有错误码。</para>
/// <para>过滤器自己出任何错都只记日志、原样返回 Jellyfin 的结果，不影响播放。12.4 之后接口形状变了也只是不生效。</para>
/// </summary>
public sealed class PlaybackInfoFilter : IAsyncActionFilter
{
    internal const string ControllerTypeName = "Jellyfin.Api.Controllers.MediaInfoController";
    internal const string ActionMethodName = "GetPostedPlaybackInfo";

    private readonly ILogger<PlaybackInfoFilter> _logger;
    private readonly Func<PluginConfiguration?> _config;

    public PlaybackInfoFilter(ILogger<PlaybackInfoFilter> logger)
        : this(logger, () => Plugin.Instance?.Configuration)
    {
    }

    internal PlaybackInfoFilter(ILogger<PlaybackInfoFilter> logger, Func<PluginConfiguration?> config)
    {
        _logger = logger;
        _config = config;
    }

    public async Task OnActionExecutionAsync(ActionExecutingContext context, ActionExecutionDelegate next)
    {
        bool apply;
        try
        {
            apply = ShouldApply(context);
        }
        catch (Exception ex)
        {
            _logger.LogWarning(ex, "按客户端能力选版本：读取请求出错，本次不调整");
            apply = false;
        }

        var executed = await next().ConfigureAwait(false);
        if (!apply)
        {
            return;
        }

        try
        {
            Apply(executed);
        }
        catch (Exception ex)
        {
            _logger.LogWarning(ex, "按客户端能力选版本：调整顺序出错，保持 Jellyfin 原顺序");
        }
    }

    internal static bool IsPostedPlaybackInfo(ActionDescriptor descriptor)
        => descriptor is ControllerActionDescriptor cad
           && string.Equals(cad.MethodInfo?.Name, ActionMethodName, StringComparison.Ordinal)
           && string.Equals(cad.ControllerTypeInfo?.FullName, ControllerTypeName, StringComparison.Ordinal);

    private bool ShouldApply(ActionExecutingContext context)
    {
        if (!DirectPlaySwitches.ServerReorder(_config()) || !IsPostedPlaybackInfo(context.ActionDescriptor))
        {
            return false;
        }

        var args = context.ActionArguments;
        args.TryGetValue("playbackInfoDto", out var dto);

        // 用户手选了版本（旧的 query 参数或请求体）：尊重，不动
        if (!string.IsNullOrEmpty(ArgOrProperty(args, "mediaSourceId", dto, "MediaSourceId") as string))
        {
            return false;
        }

        // 自动打开直播流时 Jellyfin 会把列表换成打开的那一个，不动
        if (ArgOrProperty(args, "autoOpenLiveStream", dto, "AutoOpenLiveStream") is true)
        {
            return false;
        }

        // 只在请求体带了 DeviceProfile 时：直放判断来自这台客户端自己上报的能力
        return Property(dto, "DeviceProfile") is not null;
    }

    private void Apply(ActionExecutedContext executed)
    {
        if (executed.Exception is not null && !executed.ExceptionHandled)
        {
            return;
        }

        if (executed.Result is not ObjectResult { Value: PlaybackInfoResponse info }
            || info.ErrorCode is not null
            || info.MediaSources is null)
        {
            return;
        }

        var before = info.MediaSources;
        var reordered = DirectPlayOrder.Reorder(before, s => s.SupportsDirectPlay, s => DirectPlayOrder.IsOutputPath(s.Path));
        if (reordered is null)
        {
            return;
        }

        info.MediaSources = reordered.ToArray();
        _logger.LogInformation(
            "按客户端能力选版本：{From} 不能直接播放，改为先播 {To}（PlaySessionId {Session}）",
            Describe(before[0]),
            Describe(reordered[0]),
            info.PlaySessionId);
    }

    private static string Describe(MediaSourceInfo s) => $"{s.Id} {System.IO.Path.GetFileName(s.Path ?? string.Empty)}";

    private static object? ArgOrProperty(System.Collections.Generic.IDictionary<string, object?> args, string argName, object? dto, string propertyName)
    {
        if (args.TryGetValue(argName, out var v) && v is not null)
        {
            return v;
        }

        return Property(dto, propertyName);
    }

    // PlaybackInfoDto 在 Jellyfin.Api 程序集里（不发 NuGet 包），只能按属性名读
    private static object? Property(object? obj, string name)
        => obj?.GetType().GetProperty(name)?.GetValue(obj);
}
