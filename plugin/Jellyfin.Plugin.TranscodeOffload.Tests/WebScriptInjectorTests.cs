using System.Text.Json;
using Jellyfin.Plugin.TranscodeOffload.Configuration;
using Jellyfin.Plugin.TranscodeOffload.Integration;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Hosting;
using Microsoft.Extensions.Logging.Abstractions;

// File Transformation 12.4 的替身：同名类型、同名静态方法，参数类型带静态 Parse(string)（真的是 Newtonsoft JObject）
namespace Jellyfin.Plugin.FileTransformation
{
    public sealed class FakeJObject
    {
        public string Json { get; private set; } = string.Empty;

        public static FakeJObject Parse(string json) => new() { Json = json };
    }

    public static class PluginInterface
    {
        public static List<string> Registered { get; } = new();

        public static void RegisterTransformation(FakeJObject payload) => Registered.Add(payload.Json);
    }

    public static class BrokenInterface
    {
        public static void RegisterTransformation(FakeJObject payload) => throw new InvalidOperationException("ft broken");
    }
}

namespace Jellyfin.Plugin.TranscodeOffload.Tests
{
    using Jellyfin.Plugin.FileTransformation;

    /// <summary>M-776 网页端：index.html 注入、开关、向 File Transformation 注册。</summary>
    [Collection("WebScriptInjector")]
    public class WebScriptInjectorTests
    {
        private const string Html = "<!DOCTYPE html><html><head><title>Jellyfin</title></head><body><div id=\"reactRoot\"></div></body></html>";

        [Fact]
        public void InjectsBeforeBodyEnd()
        {
            var r = WebScriptInjector.InjectScriptTag(Html);
            Assert.Contains(WebScriptInjector.ScriptTag + "</body>", r, StringComparison.Ordinal);
            Assert.Equal(Html.Length + WebScriptInjector.ScriptTag.Length, r.Length);
        }

        [Fact]
        public void InjectIsIdempotentAndHasFallbacks()
        {
            var once = WebScriptInjector.InjectScriptTag(Html);
            Assert.Equal(once, WebScriptInjector.InjectScriptTag(once));

            Assert.Equal("<head>" + WebScriptInjector.ScriptTag + "</head>", WebScriptInjector.InjectScriptTag("<head></head>"));
            Assert.Equal("no tags here", WebScriptInjector.InjectScriptTag("no tags here"));
            Assert.Equal(string.Empty, WebScriptInjector.InjectScriptTag(string.Empty));
        }

        [Theory]
        [InlineData(false, false, false, false, false)]
        [InlineData(true, false, false, false, false)]
        [InlineData(false, true, true, false, false)]
        [InlineData(true, true, false, true, false)]
        [InlineData(true, false, true, false, true)]
        [InlineData(true, true, true, true, true)]
        public void SwitchesNeedMasterAndSub(bool master, bool server, bool web, bool expectServer, bool expectWeb)
        {
            var c = new PluginConfiguration { PreferDirectPlayVersion = master, PreferDirectPlayServerReorder = server, PreferDirectPlayWebScript = web };
            Assert.Equal(expectServer, DirectPlaySwitches.ServerReorder(c));
            Assert.Equal(expectWeb, DirectPlaySwitches.WebScript(c));
            Assert.False(DirectPlaySwitches.ServerReorder(null));
            Assert.False(DirectPlaySwitches.WebScript(null));
        }

        [Fact]
        public void AllSwitchesOffByDefault()
        {
            var c = new PluginConfiguration();
            Assert.False(c.PreferDirectPlayVersion);
            Assert.False(c.PreferDirectPlayServerReorder);
            Assert.False(c.PreferDirectPlayWebScript);
        }

        [Fact]
        public void TransformOnlyInjectsWhenWebSwitchOn()
        {
            var saved = WebScriptInjector.Config;
            try
            {
                WebScriptInjector.Config = () => new PluginConfiguration { PreferDirectPlayVersion = true, PreferDirectPlayWebScript = true };
                Assert.Contains(WebScriptInjector.Marker, WebScriptInjector.Transform(new WebScriptPayload { Contents = Html }), StringComparison.Ordinal);

                WebScriptInjector.Config = () => new PluginConfiguration { PreferDirectPlayVersion = true, PreferDirectPlayServerReorder = true };
                Assert.Equal(Html, WebScriptInjector.Transform(new WebScriptPayload { Contents = Html }));

                WebScriptInjector.Config = () => null;
                Assert.Equal(Html, WebScriptInjector.Transform(new WebScriptPayload { Contents = Html }));

                // 读配置出错：原样返回
                WebScriptInjector.Config = () => throw new InvalidOperationException("cfg");
                Assert.Equal(Html, WebScriptInjector.Transform(new WebScriptPayload { Contents = Html }));
                Assert.Equal(string.Empty, WebScriptInjector.Transform(null!));
            }
            finally
            {
                WebScriptInjector.Config = saved;
            }
        }

        [Fact]
        public void NoFileTransformation_NotRegistered()
        {
            var s = WebScriptRegistrar.TryRegister(() => null, NullLogger.Instance);
            Assert.False(s.FileTransformationFound);
            Assert.False(s.Registered);
            Assert.Null(s.Error);
        }

        [Fact]
        public void RegistersCallbackThatFileTransformationCanResolve()
        {
            PluginInterface.Registered.Clear();
            var s = WebScriptRegistrar.TryRegister(() => typeof(PluginInterface), NullLogger.Instance);
            Assert.True(s.FileTransformationFound);
            Assert.True(s.Registered);
            Assert.Null(s.Error);

            using var doc = JsonDocument.Parse(Assert.Single(PluginInterface.Registered));
            var root = doc.RootElement;
            Assert.Equal(WebScriptInjector.TransformationId, Guid.Parse(root.GetProperty("id").GetString()!));
            Assert.Matches(root.GetProperty("fileNamePattern").GetString()!, "index.html");
            Assert.DoesNotMatch(root.GetProperty("fileNamePattern").GetString()!, "main.jellyfin.bundle.js");

            // 和 File Transformation 一样按程序集全名 + 类名 + 方法名找回调并调用
            var asm = AppDomain.CurrentDomain.GetAssemblies().Single(a => a.FullName == root.GetProperty("callbackAssembly").GetString());
            var method = asm.GetType(root.GetProperty("callbackClass").GetString()!)!.GetMethod(root.GetProperty("callbackMethod").GetString()!)!;
            Assert.True(method.IsStatic);
            Assert.Equal(typeof(string), method.ReturnType);
            var param = Assert.Single(method.GetParameters());
            Assert.Equal(typeof(WebScriptPayload), param.ParameterType);
        }

        [Fact]
        public void RegistrationFailureIsReportedNotThrown()
        {
            var s = WebScriptRegistrar.TryRegister(() => typeof(BrokenInterface), NullLogger.Instance);
            Assert.True(s.FileTransformationFound);
            Assert.False(s.Registered);
            Assert.Contains("ft broken", s.Error, StringComparison.Ordinal);

            var missing = WebScriptRegistrar.TryRegister(() => typeof(FakeJObject), NullLogger.Instance);
            Assert.False(missing.Registered);
            Assert.NotNull(missing.Error);

            var throwing = WebScriptRegistrar.TryRegister(() => throw new InvalidOperationException("scan"), NullLogger.Instance);
            Assert.False(throwing.Registered);
            Assert.Contains("scan", throwing.Error, StringComparison.Ordinal);
        }

        [Fact]
        public void ScriptIsEmbedded()
        {
            var js = WebScriptInjector.ReadScript();
            Assert.Contains("pickDirectPlaySource", js, StringComparison.Ordinal);
            Assert.Contains(".selectSource", js, StringComparison.Ordinal);
        }

        [Fact]
        public void RegistrarIsAHostedService()
        {
            var services = new ServiceCollection();
            services.AddLogging();
            new PluginServiceRegistrator().RegisterServices(services, null!);
            Assert.Contains(services, d => d.ServiceType == typeof(IHostedService) && d.ImplementationType == typeof(WebScriptRegistrar));
        }
    }
}
