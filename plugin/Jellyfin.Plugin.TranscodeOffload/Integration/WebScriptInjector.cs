using System;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Runtime.Loader;
using System.Threading;
using System.Threading.Tasks;
using Jellyfin.Plugin.TranscodeOffload.Configuration;
using Microsoft.Extensions.Hosting;
using Microsoft.Extensions.Logging;

namespace Jellyfin.Plugin.TranscodeOffload.Integration;

/// <summary>总开关 + 子开关的组合判断（M-776）。</summary>
public static class DirectPlaySwitches
{
    public static bool ServerReorder(PluginConfiguration? c) => c is not null && c.PreferDirectPlayVersion && c.PreferDirectPlayServerReorder;

    public static bool WebScript(PluginConfiguration? c) => c is not null && c.PreferDirectPlayVersion && c.PreferDirectPlayWebScript;

    /// <summary>播放时自动选版本至少有一路开着（总开关 + 任一子开关）：<c>default_is_source</c> 不再算待人工（M-811）。</summary>
    public static bool AnyActive(PluginConfiguration? c) => ServerReorder(c) || WebScript(c);
}

/// <summary>File Transformation 回调收到的对象（它把 <c>{"contents": "..."}</c> 用 Newtonsoft 转成回调参数的类型）。</summary>
public sealed class WebScriptPayload
{
    public string? Contents { get; set; }
}

/// <summary>
/// 网页端按浏览器能力选版本（M-776）：经 File Transformation 插件（12.4 版 <c>Release-12.4.0</c>）往 jellyfin-web 的
/// <c>index.html</c> 加一行 <c>&lt;script&gt;</c>，加载插件自己提供的 <c>/TranscodeOffload/web/directplay.js</c>。
/// 回调每次请求 index.html 都会调用，在这里看开关：关着就原样返回（不用重启，浏览器靠 ETag 重新取）。
/// </summary>
public static class WebScriptInjector
{
    /// <summary>File Transformation 里这条改写的 id（固定，重复注册会覆盖同一条）。</summary>
    public static readonly Guid TransformationId = Guid.Parse("4b0c7a3e-5d41-4c8e-9a52-7f6d3e1b2c90");

    public const string Marker = "data-transcode-offload=\"directplay\"";

    /// <summary>index.html 在 /web/ 下，脚本在 /TranscodeOffload/web/ 下；用相对路径，带 BaseUrl 的部署也能用。</summary>
    public const string ScriptTag = "<script defer src=\"../TranscodeOffload/web/directplay.js\" " + Marker + "></script>";

    public const string FileNamePattern = "(^|/)index\\.html$";

    internal static Func<PluginConfiguration?> Config { get; set; } = () => Plugin.Instance?.Configuration;

    /// <summary>File Transformation 反射调用的回调：必须是 public static、名字唯一、一个参数、返回 string。</summary>
    public static string Transform(WebScriptPayload payload)
    {
        var html = payload?.Contents ?? string.Empty;
        try
        {
            return DirectPlaySwitches.WebScript(Config()) ? InjectScriptTag(html) : html;
        }
        catch
        {
            return html;
        }
    }

    /// <summary>加在最后一个 <c>&lt;/body&gt;</c> 前；没有就加在 <c>&lt;/head&gt;</c> 前；都没有就不改。已经有就不重复加。</summary>
    public static string InjectScriptTag(string html)
    {
        if (string.IsNullOrEmpty(html) || html.Contains(Marker, StringComparison.Ordinal))
        {
            return html ?? string.Empty;
        }

        var at = html.LastIndexOf("</body>", StringComparison.OrdinalIgnoreCase);
        if (at < 0)
        {
            at = html.LastIndexOf("</head>", StringComparison.OrdinalIgnoreCase);
        }

        return at < 0 ? html : html.Insert(at, ScriptTag);
    }

    /// <summary>脚本内容（嵌入资源）。</summary>
    public static string ReadScript()
    {
        var asm = typeof(WebScriptInjector).Assembly;
        var name = typeof(Plugin).Namespace + ".Web.directplay.js";
        using var s = asm.GetManifestResourceStream(name) ?? throw new InvalidOperationException("missing resource " + name);
        using var r = new StreamReader(s);
        return r.ReadToEnd();
    }
}

/// <summary>向 File Transformation 注册的结果，给配置页显示。</summary>
public sealed class WebScriptStatus
{
    public bool FileTransformationFound { get; set; }

    public bool Registered { get; set; }

    public string? Error { get; set; }

    public bool Enabled { get; set; }
}

/// <summary>
/// 启动时（插件都已实例化之后）检测 File Transformation：装了就注册 index.html 改写，没装就什么都不做。
/// 按它 README 的办法走反射（插件各在自己的加载上下文里，不能直接引用）：
/// <c>Jellyfin.Plugin.FileTransformation.PluginInterface.RegisterTransformation(JObject)</c>。
/// JObject 不直接引用 Newtonsoft，按参数类型的静态 <c>Parse(string)</c> 构造。出任何错只记日志。
/// </summary>
public sealed class WebScriptRegistrar : IHostedService
{
    internal const string InterfaceTypeName = "Jellyfin.Plugin.FileTransformation.PluginInterface";

    private readonly ILogger<WebScriptRegistrar> _logger;

    public WebScriptRegistrar(ILogger<WebScriptRegistrar> logger)
    {
        _logger = logger;
    }

    public static WebScriptStatus Status { get; private set; } = new();

    public Task StartAsync(CancellationToken cancellationToken)
    {
        Status = TryRegister(FindInterfaceType, _logger);
        return Task.CompletedTask;
    }

    public Task StopAsync(CancellationToken cancellationToken) => Task.CompletedTask;

    internal static Type? FindInterfaceType()
        => AssemblyLoadContext.All
            .SelectMany(c => c.Assemblies)
            .Where(a => a.FullName?.Contains(".FileTransformation", StringComparison.Ordinal) ?? false)
            .Select(a => a.GetType(InterfaceTypeName))
            .FirstOrDefault(t => t is not null);

    internal static string PayloadJson()
    {
        var t = typeof(WebScriptInjector);
        return System.Text.Json.JsonSerializer.Serialize(new
        {
            id = WebScriptInjector.TransformationId.ToString(),
            fileNamePattern = WebScriptInjector.FileNamePattern,
            callbackAssembly = t.Assembly.FullName,
            callbackClass = t.FullName,
            callbackMethod = nameof(WebScriptInjector.Transform),
        });
    }

    internal static WebScriptStatus TryRegister(Func<Type?> findInterface, ILogger logger)
    {
        var status = new WebScriptStatus();
        try
        {
            var iface = findInterface();
            if (iface is null)
            {
                logger.LogInformation("网页选版本脚本：没装 File Transformation 插件，不注入");
                return status;
            }

            status.FileTransformationFound = true;
            var register = iface.GetMethod("RegisterTransformation", BindingFlags.Public | BindingFlags.Static)
                ?? throw new MissingMethodException(InterfaceTypeName, "RegisterTransformation");
            var parameters = register.GetParameters();
            if (parameters.Length != 1)
            {
                throw new MissingMethodException(InterfaceTypeName, "RegisterTransformation(JObject)");
            }

            var parse = parameters[0].ParameterType.GetMethod("Parse", BindingFlags.Public | BindingFlags.Static, new[] { typeof(string) })
                ?? throw new MissingMethodException(parameters[0].ParameterType.FullName, "Parse(string)");
            var payload = parse.Invoke(null, new object?[] { PayloadJson() });
            register.Invoke(null, new[] { payload });
            status.Registered = true;
            logger.LogInformation("网页选版本脚本：已向 File Transformation 注册 index.html 改写（开关关着时原样返回）");
        }
        catch (Exception ex)
        {
            var inner = ex is TargetInvocationException { InnerException: { } ie } ? ie : ex;
            status.Error = inner.GetType().Name + ": " + inner.Message;
            logger.LogWarning(inner, "网页选版本脚本：向 File Transformation 注册失败，网页端不生效");
        }

        return status;
    }
}
