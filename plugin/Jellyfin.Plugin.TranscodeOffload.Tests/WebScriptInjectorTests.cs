using System.Text.Json;
using System.Xml.Serialization;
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

    /// <summary>M-776 / M-815 网页端：index.html 注入、开关、向 File Transformation 注册。</summary>
    [Collection("WebScriptInjector")]
    public class WebScriptInjectorTests
    {
        private const string Html = "<!DOCTYPE html><html><head><title>Jellyfin</title></head><body><div id=\"reactRoot\"></div></body></html>";

        // 和 jellyfin-web 12.4 的 index.html 结构一样：head 带属性，自己的 bundle 是 head 里的 defer 脚本
        private const string JellyfinHtml = "<!DOCTYPE html><html class=\"preload\" dir=\"ltr\"><head lang=\"en\"><meta charset=\"utf-8\">"
            + "<script defer=\"defer\" src=\"runtime.bundle.js\"></script><script defer=\"defer\" src=\"main.jellyfin.bundle.js\"></script>"
            + "</head><body dir=\"ltr\"><div class=\"backdropContainer\"></div><header class=\"skinHeader\"></header></body></html>";

        private static PluginConfiguration Cfg(bool pgs, bool master = false, bool server = false, bool web = false)
            => new() { DefaultRenderPgsWebScript = pgs, PreferDirectPlayVersion = master, PreferDirectPlayServerReorder = server, PreferDirectPlayWebScript = web };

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
        public void DirectPlaySwitchesOffByDefault_PgsDefaultOn()
        {
            var c = new PluginConfiguration();
            Assert.False(c.PreferDirectPlayVersion);
            Assert.False(c.PreferDirectPlayServerReorder);
            Assert.False(c.PreferDirectPlayWebScript);
            Assert.True(c.DefaultRenderPgsWebScript);
            Assert.True(PgsDefaultSwitch.On(c));
            Assert.False(PgsDefaultSwitch.On(null));
        }

        [Fact]
        public void PgsDefaultIndependentOfOtherSwitches()
        {
            Assert.True(PgsDefaultSwitch.On(new PluginConfiguration { Enabled = false, PreferDirectPlayVersion = false }));
            Assert.False(PgsDefaultSwitch.On(new PluginConfiguration { DefaultRenderPgsWebScript = false, Enabled = true, PreferDirectPlayVersion = true, PreferDirectPlayWebScript = true }));
            // 选版本开关不受它影响
            Assert.False(DirectPlaySwitches.WebScript(Cfg(pgs: true)));
            Assert.True(DirectPlaySwitches.WebScript(Cfg(pgs: false, master: true, web: true)));
        }

        [Fact]
        public void OldSavedConfigWithoutTheElement_DeserializesAsOn()
        {
            // 线上已保存的配置 XML 里没有这一项：升级后按默认值（开）读出；明确存了 false 的保持 false
            var xs = new XmlSerializer(typeof(PluginConfiguration));
            const string Old = "<?xml version=\"1.0\"?><PluginConfiguration xmlns:xsi=\"http://www.w3.org/2001/XMLSchema-instance\" xmlns:xsd=\"http://www.w3.org/2001/XMLSchema\">"
                + "<Enabled>true</Enabled><PreferDirectPlayVersion>true</PreferDirectPlayVersion><PreferDirectPlayWebScript>true</PreferDirectPlayWebScript></PluginConfiguration>";
            var old = (PluginConfiguration)xs.Deserialize(new StringReader(Old))!;
            Assert.True(old.DefaultRenderPgsWebScript);
            Assert.True(old.PreferDirectPlayWebScript);

            var off = (PluginConfiguration)xs.Deserialize(new StringReader(Old.Replace("</PluginConfiguration>", "<DefaultRenderPgsWebScript>false</DefaultRenderPgsWebScript></PluginConfiguration>", StringComparison.Ordinal)))!;
            Assert.False(off.DefaultRenderPgsWebScript);
        }

        [Fact]
        public void PgsTagGoesRightAfterHeadOpen_BeforeJellyfinScripts()
        {
            var r = WebScriptInjector.InjectPgsScriptTag(JellyfinHtml);
            Assert.Contains("<head lang=\"en\">" + WebScriptInjector.PgsScriptTag + "<meta", r, StringComparison.Ordinal);
            Assert.True(r.IndexOf(WebScriptInjector.PgsMarker, StringComparison.Ordinal) < r.IndexOf("runtime.bundle.js", StringComparison.Ordinal));
            Assert.Equal(JellyfinHtml.Length + WebScriptInjector.PgsScriptTag.Length, r.Length);
            Assert.Contains(" defer ", WebScriptInjector.PgsScriptTag, StringComparison.Ordinal);
            // <header> 不是 <head>
            Assert.Equal(1, CountOf(r, WebScriptInjector.PgsMarker));
            Assert.DoesNotContain("<header class=\"skinHeader\">" + WebScriptInjector.PgsScriptTag, r, StringComparison.Ordinal);

            Assert.Equal("<html><HEAD>" + WebScriptInjector.PgsScriptTag + "</HEAD></html>", WebScriptInjector.InjectPgsScriptTag("<html><HEAD></HEAD></html>"));
        }

        [Fact]
        public void PgsInjectIsIdempotentAndHasFallbacks()
        {
            var once = WebScriptInjector.InjectPgsScriptTag(Html);
            Assert.Equal(once, WebScriptInjector.InjectPgsScriptTag(once));

            Assert.Equal("x" + WebScriptInjector.PgsScriptTag + "</head>", WebScriptInjector.InjectPgsScriptTag("x</head>"));
            Assert.Equal("<header></header>" + WebScriptInjector.PgsScriptTag + "</body>", WebScriptInjector.InjectPgsScriptTag("<header></header></body>"));
            Assert.Equal("no tags here", WebScriptInjector.InjectPgsScriptTag("no tags here"));
            Assert.Equal(string.Empty, WebScriptInjector.InjectPgsScriptTag(string.Empty));
            Assert.Equal(string.Empty, WebScriptInjector.InjectPgsScriptTag(null!));
        }

        [Fact]
        public void TransformInjectsEachScriptByItsOwnSwitch()
        {
            var saved = WebScriptInjector.Config;
            try
            {
                // 只开 PGS（默认配置就是这样）：只加 PGS 脚本
                WebScriptInjector.Config = () => new PluginConfiguration();
                var r = WebScriptInjector.Transform(new WebScriptPayload { Contents = JellyfinHtml });
                Assert.Equal(1, CountOf(r, WebScriptInjector.PgsMarker));
                Assert.DoesNotContain(WebScriptInjector.Marker, r, StringComparison.Ordinal);

                // 两个都开：各加一次，位置各自独立；对已注入的内容再跑一遍不重复
                WebScriptInjector.Config = () => Cfg(pgs: true, master: true, web: true);
                r = WebScriptInjector.Transform(new WebScriptPayload { Contents = JellyfinHtml });
                Assert.Equal(1, CountOf(r, WebScriptInjector.PgsMarker));
                Assert.Equal(1, CountOf(r, WebScriptInjector.Marker));
                Assert.True(r.IndexOf(WebScriptInjector.PgsMarker, StringComparison.Ordinal) < r.IndexOf("main.jellyfin.bundle.js", StringComparison.Ordinal));
                Assert.Contains(WebScriptInjector.ScriptTag + "</body>", r, StringComparison.Ordinal);
                Assert.Equal(r, WebScriptInjector.Transform(new WebScriptPayload { Contents = r }));

                // 只开选版本
                WebScriptInjector.Config = () => Cfg(pgs: false, master: true, web: true);
                r = WebScriptInjector.Transform(new WebScriptPayload { Contents = JellyfinHtml });
                Assert.DoesNotContain(WebScriptInjector.PgsMarker, r, StringComparison.Ordinal);
                Assert.Equal(1, CountOf(r, WebScriptInjector.Marker));

                // 都关：原样
                WebScriptInjector.Config = () => Cfg(pgs: false);
                Assert.Equal(JellyfinHtml, WebScriptInjector.Transform(new WebScriptPayload { Contents = JellyfinHtml }));
            }
            finally
            {
                WebScriptInjector.Config = saved;
            }
        }

        [Fact]
        public void PgsScriptBodyFollowsSwitch()
        {
            var saved = WebScriptInjector.Config;
            try
            {
                WebScriptInjector.Config = () => new PluginConfiguration();
                var on = WebScriptInjector.PgsScriptBody();
                Assert.Contains("subtitlerenderpgs", on, StringComparison.Ordinal);
                Assert.Contains("tow-pgs-default-v1", on, StringComparison.Ordinal);

                WebScriptInjector.Config = () => Cfg(pgs: false, master: true, web: true);
                Assert.Equal(WebScriptInjector.PgsScriptOff, WebScriptInjector.PgsScriptBody());

                WebScriptInjector.Config = () => null;
                Assert.Equal(WebScriptInjector.PgsScriptOff, WebScriptInjector.PgsScriptBody());

                WebScriptInjector.Config = () => throw new InvalidOperationException("cfg");
                Assert.Equal(WebScriptInjector.PgsScriptOff, WebScriptInjector.PgsScriptBody());
                Assert.DoesNotContain("localStorage", WebScriptInjector.PgsScriptOff, StringComparison.Ordinal);
            }
            finally
            {
                WebScriptInjector.Config = saved;
            }
        }

        [Fact]
        public void TransformOnlyInjectsWhenWebSwitchOn()
        {
            var saved = WebScriptInjector.Config;
            try
            {
                WebScriptInjector.Config = () => Cfg(pgs: false, master: true, web: true);
                Assert.Contains(WebScriptInjector.Marker, WebScriptInjector.Transform(new WebScriptPayload { Contents = Html }), StringComparison.Ordinal);

                WebScriptInjector.Config = () => Cfg(pgs: false, master: true, server: true);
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

            var pgs = WebScriptInjector.ReadResource("pgsdefault.js");
            Assert.Contains("applyDefault", pgs, StringComparison.Ordinal);
        }

        private static int CountOf(string s, string part)
        {
            var n = 0;
            for (var i = s.IndexOf(part, StringComparison.Ordinal); i >= 0; i = s.IndexOf(part, i + part.Length, StringComparison.Ordinal))
            {
                n++;
            }

            return n;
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
