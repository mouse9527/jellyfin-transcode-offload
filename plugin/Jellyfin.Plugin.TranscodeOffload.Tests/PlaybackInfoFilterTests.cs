using System.Reflection;
using Jellyfin.Plugin.TranscodeOffload.Configuration;
using Jellyfin.Plugin.TranscodeOffload.Integration;
using MediaBrowser.Model.Dlna;
using MediaBrowser.Model.Dto;
using MediaBrowser.Model.MediaInfo;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.Mvc.Controllers;
using Microsoft.AspNetCore.Mvc.Filters;
using Microsoft.AspNetCore.Routing;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Logging.Abstractions;
using Microsoft.Extensions.Options;

// 和 Jellyfin 12.4 同名的替身：过滤器按控制器全名 + 方法名认 POST PlaybackInfo，按属性名读请求体
namespace Jellyfin.Api.Controllers
{
    public class MediaInfoController
    {
        public object? GetPostedPlaybackInfo() => null;

        public object? GetPlaybackInfo() => null;
    }
}

namespace Jellyfin.Api.Models.MediaInfoDtos
{
    public class PlaybackInfoDto
    {
        public string? MediaSourceId { get; set; }

        public DeviceProfile? DeviceProfile { get; set; }

        public bool? AutoOpenLiveStream { get; set; }
    }
}

namespace Jellyfin.Plugin.TranscodeOffload.Tests
{
    using Jellyfin.Api.Controllers;
    using Jellyfin.Api.Models.MediaInfoDtos;

    /// <summary>M-776：PlaybackInfo 过滤器的生效条件、调整结果、异常兜底，以及它确实进了 MVC 全局过滤器。</summary>
    public class PlaybackInfoFilterTests
    {
        private const string SourcePath = "/media/Movies/Foo (2020)/Foo (2020).mkv";
        private const string OutputPath = "/media/Movies/Foo (2020)/Foo (2020) - 1080p HEVC SDR.mp4";

        private static PlaybackInfoResponse Info(bool sourceDirect = false, bool outputDirect = true) => new()
        {
            PlaySessionId = "s1",
            MediaSources = new[]
            {
                new MediaSourceInfo { Id = "src", Path = SourcePath, SupportsDirectPlay = sourceDirect },
                new MediaSourceInfo { Id = "out", Path = OutputPath, SupportsDirectPlay = outputDirect },
            },
        };

        private static PlaybackInfoDto Dto(string? mediaSourceId = null, bool profile = true, bool? autoOpen = null)
            => new() { MediaSourceId = mediaSourceId, DeviceProfile = profile ? new DeviceProfile() : null, AutoOpenLiveStream = autoOpen };

        private static async Task<string[]> Run(
            PlaybackInfoResponse info,
            PlaybackInfoDto? dto,
            bool enabled = true,
            string action = nameof(MediaInfoController.GetPostedPlaybackInfo),
            string? queryMediaSourceId = null,
            Exception? actionException = null,
            object? resultOverride = null)
        {
            var descriptor = new ControllerActionDescriptor
            {
                ControllerName = "MediaInfo",
                ActionName = action,
                MethodInfo = typeof(MediaInfoController).GetMethod(action)!,
                ControllerTypeInfo = typeof(MediaInfoController).GetTypeInfo(),
            };
            var actionContext = new ActionContext(new DefaultHttpContext(), new RouteData(), descriptor);
            var args = new Dictionary<string, object?> { ["playbackInfoDto"] = dto, ["mediaSourceId"] = queryMediaSourceId };
            var executing = new ActionExecutingContext(actionContext, new List<IFilterMetadata>(), args, new MediaInfoController());

            var filter = new PlaybackInfoFilter(
                NullLogger<PlaybackInfoFilter>.Instance,
                () => new PluginConfiguration { PreferDirectPlayVersion = enabled, PreferDirectPlayServerReorder = enabled });

            await filter.OnActionExecutionAsync(executing, () => Task.FromResult(
                new ActionExecutedContext(actionContext, new List<IFilterMetadata>(), new MediaInfoController())
                {
                    Result = actionException is null ? (IActionResult)(resultOverride ?? new ObjectResult(info)) : null,
                    Exception = actionException,
                }));

            return info.MediaSources.Select(s => s.Id).ToArray();
        }

        [Fact]
        public async Task EnabledMovesDirectPlayableVersionFirst()
            => Assert.Equal(new[] { "out", "src" }, await Run(Info(), Dto()));

        [Fact]
        public async Task BothDirectPlay_KeepsOriginalFirst()
            => Assert.Equal(new[] { "src", "out" }, await Run(Info(sourceDirect: true), Dto()));

        [Fact]
        public async Task NoneDirectPlays_Unchanged()
            => Assert.Equal(new[] { "src", "out" }, await Run(Info(outputDirect: false), Dto()));

        [Fact]
        public async Task DisabledByDefault()
        {
            Assert.False(new PluginConfiguration().PreferDirectPlayVersion);
            Assert.False(new PluginConfiguration().PreferDirectPlayServerReorder);
            Assert.Equal(new[] { "src", "out" }, await Run(Info(), Dto(), enabled: false));
        }

        [Fact]
        public async Task NeedsBothMasterAndServerSubSwitch()
        {
            async Task<string[]> With(PluginConfiguration c)
            {
                var info = Info();
                var descriptor = new ControllerActionDescriptor
                {
                    MethodInfo = typeof(MediaInfoController).GetMethod(nameof(MediaInfoController.GetPostedPlaybackInfo))!,
                    ControllerTypeInfo = typeof(MediaInfoController).GetTypeInfo(),
                };
                var actionContext = new ActionContext(new DefaultHttpContext(), new RouteData(), descriptor);
                var executing = new ActionExecutingContext(
                    actionContext, new List<IFilterMetadata>(), new Dictionary<string, object?> { ["playbackInfoDto"] = Dto() }, new object());
                await new PlaybackInfoFilter(NullLogger<PlaybackInfoFilter>.Instance, () => c).OnActionExecutionAsync(executing, () => Task.FromResult(
                    new ActionExecutedContext(actionContext, new List<IFilterMetadata>(), new object()) { Result = new ObjectResult(info) }));
                return info.MediaSources.Select(s => s.Id).ToArray();
            }

            Assert.Equal(new[] { "src", "out" }, await With(new PluginConfiguration { PreferDirectPlayVersion = true }));
            Assert.Equal(new[] { "src", "out" }, await With(new PluginConfiguration { PreferDirectPlayServerReorder = true }));
            Assert.Equal(new[] { "src", "out" }, await With(new PluginConfiguration { PreferDirectPlayVersion = true, PreferDirectPlayWebScript = true }));
            Assert.Equal(new[] { "out", "src" }, await With(new PluginConfiguration { PreferDirectPlayVersion = true, PreferDirectPlayServerReorder = true }));
        }

        [Fact]
        public async Task UserPickedVersionIsRespected()
        {
            Assert.Equal(new[] { "src", "out" }, await Run(Info(), Dto(mediaSourceId: "src")));
            Assert.Equal(new[] { "src", "out" }, await Run(Info(), Dto(), queryMediaSourceId: "src"));
        }

        [Fact]
        public async Task NoDeviceProfileInBody_Unchanged()
        {
            Assert.Equal(new[] { "src", "out" }, await Run(Info(), Dto(profile: false)));
            Assert.Equal(new[] { "src", "out" }, await Run(Info(), dto: null));
        }

        [Fact]
        public async Task AutoOpenLiveStream_Unchanged()
            => Assert.Equal(new[] { "src", "out" }, await Run(Info(), Dto(autoOpen: true)));

        [Fact]
        public async Task OtherActionsUntouched()
            => Assert.Equal(new[] { "src", "out" }, await Run(Info(), Dto(), action: nameof(MediaInfoController.GetPlaybackInfo)));

        [Fact]
        public async Task ErrorResponsesUntouched()
        {
            var info = Info();
            info.ErrorCode = PlaybackErrorCode.NoCompatibleStream;
            Assert.Equal(new[] { "src", "out" }, await Run(info, Dto()));
        }

        [Fact]
        public async Task NonObjectResultOrActionExceptionIsLeftAlone()
        {
            Assert.Equal(new[] { "src", "out" }, await Run(Info(), Dto(), resultOverride: new NotFoundResult()));
            Assert.Equal(new[] { "src", "out" }, await Run(Info(), Dto(), actionException: new InvalidOperationException("boom")));
        }

        [Fact]
        public async Task OwnFailuresAreSwallowed()
        {
            // MediaSources 里有 null：排序时出错，过滤器吞掉，Jellyfin 的结果原样返回
            var info = new PlaybackInfoResponse { MediaSources = new MediaSourceInfo[] { null!, new() { Id = "out", Path = OutputPath } } };
            var descriptor = new ControllerActionDescriptor
            {
                MethodInfo = typeof(MediaInfoController).GetMethod(nameof(MediaInfoController.GetPostedPlaybackInfo))!,
                ControllerTypeInfo = typeof(MediaInfoController).GetTypeInfo(),
            };
            var actionContext = new ActionContext(new DefaultHttpContext(), new RouteData(), descriptor);
            var executing = new ActionExecutingContext(
                actionContext, new List<IFilterMetadata>(), new Dictionary<string, object?> { ["playbackInfoDto"] = Dto() }, new object());
            var filter = new PlaybackInfoFilter(NullLogger<PlaybackInfoFilter>.Instance, () => new PluginConfiguration { PreferDirectPlayVersion = true, PreferDirectPlayServerReorder = true });

            await filter.OnActionExecutionAsync(executing, () => Task.FromResult(
                new ActionExecutedContext(actionContext, new List<IFilterMetadata>(), new object()) { Result = new ObjectResult(info) }));

            Assert.Null(info.MediaSources[0]);

            // 读配置出错：也只是不生效，动作照常执行
            var throwing = new PlaybackInfoFilter(NullLogger<PlaybackInfoFilter>.Instance, () => throw new InvalidOperationException("cfg"));
            var ran = false;
            await throwing.OnActionExecutionAsync(executing, () =>
            {
                ran = true;
                return Task.FromResult(new ActionExecutedContext(actionContext, new List<IFilterMetadata>(), new object()) { Result = new ObjectResult(Info()) });
            });
            Assert.True(ran);
        }

        [Fact]
        public void RegisteredAsGlobalMvcFilter()
        {
            // Jellyfin 12.4：ApplicationHost.Init 先注册插件服务（PluginManager.RegisterServices），Startup 再 AddMvc，同一个服务集合
            var services = new ServiceCollection();
            services.AddLogging();
            new PluginServiceRegistrator().RegisterServices(services, null!);
            services.AddMvc();

            using var sp = services.BuildServiceProvider();
            var filters = sp.GetRequiredService<IOptions<MvcOptions>>().Value.Filters;
            Assert.Contains(filters, f => f is ServiceFilterAttribute s && s.ServiceType == typeof(PlaybackInfoFilter));
            Assert.NotNull(sp.GetRequiredService<PlaybackInfoFilter>());
        }
    }
}
