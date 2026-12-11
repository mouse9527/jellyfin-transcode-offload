using System;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Runtime.Loader;
using System.Text.RegularExpressions;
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

/// <summary>网页默认打开 PGS 字幕渲染（M-815）的开关：独立的一个开关，不受总开关 <c>Enabled</c> 和选版本开关影响。</summary>
public static class PgsDefaultSwitch
{
    public static bool On(PluginConfiguration? c) => c is not null && c.DefaultRenderPgsWebScript;
}

/// <summary>File Transformation 回调收到的对象（它把 <c>{"contents": "..."}</c> 用 Newtonsoft 转成回调参数的类型）。</summary>
public sealed class WebScriptPayload
{
    public string? Contents { get; set; }
}

/// <summary>
/// 经 File Transformation 插件（12.4 版 <c>Release-12.4.0</c>）往 jellyfin-web 的 <c>index.html</c> 加 <c>&lt;script&gt;</c>，
/// 加载插件自己提供的脚本：
/// <list type="bullet">
/// <item>网页端按浏览器能力选版本（M-776）：<c>/TranscodeOffload/web/directplay.js</c>，加在 <c>&lt;/body&gt;</c> 前；</item>
/// <item>网页默认打开 PGS 字幕渲染（M-815）：<c>/TranscodeOffload/web/pgsdefault.js</c>，加在 <c>&lt;head&gt;</c> 最前面，
/// 比 jellyfin-web 自己的脚本先执行。</item>
/// </list>
/// 两个脚本各看各的开关，共用同一条改写。回调每次请求 index.html 都会调用，在这里看开关：关着就不加
/// （不用重启，浏览器靠 ETag 重新取）。
/// </summary>
public static class WebScriptInjector
{
    /// <summary>File Transformation 里这条改写的 id（固定，重复注册会覆盖同一条）。</summary>
    public static readonly Guid TransformationId = Guid.Parse("4b0c7a3e-5d41-4c8e-9a52-7f6d3e1b2c90");

    public const string Marker = "data-transcode-offload=\"directplay\"";

    /// <summary>index.html 在 /web/ 下，脚本在 /TranscodeOffload/web/ 下；用相对路径，带 BaseUrl 的部署也能用。</summary>
    public const string ScriptTag = "<script defer src=\"../TranscodeOffload/web/directplay.js\" " + Marker + "></script>";

    /// <summary>M-815 默认 PGS 渲染脚本的标记。</summary>
    public const string PgsMarker = "data-transcode-offload=\"pgsdefault\"";

    /// <summary>
    /// 带 <c>defer</c>（不阻塞页面渲染）。defer 脚本按文档顺序执行，放在 <c>&lt;head&gt;</c> 最前面就排在 jellyfin-web 所有脚本之前，
    /// 第一次播放前一定已经写好 localStorage。
    /// </summary>
    public const string PgsScriptTag = "<script defer src=\"../TranscodeOffload/web/pgsdefault.js\" " + PgsMarker + "></script>";

    /// <summary>开关关着时脚本接口回的内容（旧的 index.html 缓存还在引用脚本时，也什么都不做）。</summary>
    public const string PgsScriptOff = "/* Transcode Offload: DefaultRenderPgsWebScript is off */\n";

    public const string FileNamePattern = "(^|/)index\\.html$";

    private static readonly Regex HeadOpen = new("<head(\\s[^>]*)?>", RegexOptions.IgnoreCase | RegexOptions.CultureInvariant, TimeSpan.FromSeconds(1));

    internal static Func<PluginConfiguration?> Config { get; set; } = () => Plugin.Instance?.Configuration;

    /// <summary>File Transformation 反射调用的回调：必须是 public static、名字唯一、一个参数、返回 string。</summary>
    public static string Transform(WebScriptPayload payload)
    {
        var html = payload?.Contents ?? string.Empty;
        PluginConfiguration? c;
        try
        {
            c = Config();
        }
        catch
        {
            return html;
        }

        // 两个脚本互不影响：一个出错，另一个照常
        var result = html;
        try
        {
            if (PgsDefaultSwitch.On(c))
            {
                result = InjectPgsScriptTag(result);
            }
        }
        catch
        {
            // 不加这一行
        }

        try
        {
            if (DirectPlaySwitches.WebScript(c))
            {
                result = InjectScriptTag(result);
            }
        }
        catch
        {
            // 不加这一行
        }

        return result;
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

    /// <summary>
    /// 加在 <c>&lt;head&gt;</c>（可带属性）的紧后面；没有就加在 <c>&lt;/head&gt;</c> 前，再没有就加在最后一个 <c>&lt;/body&gt;</c> 前；
    /// 都没有就不改。已经有就不重复加。
    /// </summary>
    public static string InjectPgsScriptTag(string html)
    {
        if (string.IsNullOrEmpty(html) || html.Contains(PgsMarker, StringComparison.Ordinal))
        {
            return html ?? string.Empty;
        }

        var m = HeadOpen.Match(html);
        if (m.Success)
        {
            return html.Insert(m.Index + m.Length, PgsScriptTag);
        }

        var at = html.IndexOf("</head>", StringComparison.OrdinalIgnoreCase);
        if (at < 0)
        {
            at = html.LastIndexOf("</body>", StringComparison.OrdinalIgnoreCase);
        }

        return at < 0 ? html : html.Insert(at, PgsScriptTag);
    }

    /// <summary>选版本脚本内容（嵌入资源）。</summary>
    public static string ReadScript() => ReadResource("directplay.js");

    /// <summary>
    /// 默认 PGS 渲染脚本接口回的内容：开关开着回脚本，关着（或读配置出错）回一段空注释。
    /// 这样即使浏览器拿的是开关关掉之前的 index.html，也不会再写 localStorage。
    /// </summary>
    public static string PgsScriptBody()
    {
        try
        {
            return PgsDefaultSwitch.On(Config()) ? ReadResource("pgsdefault.js") : PgsScriptOff;
        }
        catch
        {
            return PgsScriptOff;
        }
    }

    internal static string ReadResource(string file)
    {
        var asm = typeof(WebScriptInjector).Assembly;
        var name = typeof(Plugin).Namespace + ".Web." + file;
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

    /// <summary>选版本脚本（M-776）是否在注入。</summary>
    public bool Enabled { get; set; }

    /// <summary>默认 PGS 渲染脚本（M-815）是否在注入。</summary>
    public bool PgsDefaultEnabled { get; set; }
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
                logger.LogInformation("网页注入脚本（选版本 / 默认 PGS 渲染）：没装 File Transformation 插件，不注入");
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
            logger.LogInformation("网页注入脚本（选版本 / 默认 PGS 渲染）：已向 File Transformation 注册 index.html 改写（各自的开关关着时不加）");
        }
        catch (Exception ex)
        {
            var inner = ex is TargetInvocationException { InnerException: { } ie } ? ie : ex;
            status.Error = inner.GetType().Name + ": " + inner.Message;
            logger.LogWarning(inner, "网页注入脚本（选版本 / 默认 PGS 渲染）：向 File Transformation 注册失败，网页端不生效");
        }

        return status;
    }
}
