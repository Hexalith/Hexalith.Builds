// <copyright file="FakeCutoverGateway.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.ModuleTool.Tests;

using System.Collections.Concurrent;
using System.Net;
using System.Text;

using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Hosting;
using Microsoft.AspNetCore.Http;
using Microsoft.Extensions.Logging;
using Microsoft.Extensions.Primitives;

/// <summary>A loopback gateway whose writer protocol remains unhealthy until activation succeeds.</summary>
internal sealed class FakeCutoverGateway : IAsyncDisposable
{
    private readonly WebApplication _application;
    private readonly bool _hangActivation;
    private volatile bool _activated;

    private FakeCutoverGateway(WebApplication application, bool hangActivation)
    {
        _application = application;
        _hangActivation = hangActivation;
    }

    /// <summary>Gets the endpoint of the already-bound loopback listener.</summary>
    internal Uri Endpoint => new(_application.Urls.Single());

    /// <summary>Gets the captured authorization headers of activation requests.</summary>
    internal ConcurrentQueue<string?> Authorizations { get; } = new();

    /// <summary>Gets the captured bodies of activation requests.</summary>
    internal ConcurrentQueue<string> Bodies { get; } = new();

    /// <inheritdoc/>
    public async ValueTask DisposeAsync()
    {
        try
        {
            await _application.StopAsync().ConfigureAwait(false);
        }
        finally
        {
            await _application.DisposeAsync().ConfigureAwait(false);
        }
    }

    /// <summary>Starts the fixture with a single operating-system-assigned loopback listener.</summary>
    /// <param name="cancellationToken">The test cancellation token.</param>
    /// <param name="hangActivation">Whether activation waits until its request is cancelled.</param>
    /// <returns>The started gateway.</returns>
    internal static async Task<FakeCutoverGateway> StartAsync(CancellationToken cancellationToken, bool hangActivation = false)
    {
        WebApplicationBuilder builder = WebApplication.CreateSlimBuilder();
        _ = builder.Logging.ClearProviders();

        // The socket stays bound from port selection through request handling. Reserving and
        // releasing a socket before starting the HTTP server lets parallel fixtures steal the port.
        _ = builder.WebHost.ConfigureKestrel(options => options.Listen(IPAddress.Loopback, 0));
        WebApplication application = builder.Build();
        FakeCutoverGateway gateway = new(application, hangActivation);
        application.Run(gateway.ServeAsync);
        try
        {
            await application.StartAsync(cancellationToken).ConfigureAwait(false);
            return gateway;
        }
        catch
        {
            await application.DisposeAsync().ConfigureAwait(false);
            throw;
        }
    }

    private static Task RespondAsync(HttpContext context, int status, string body)
    {
        context.Response.StatusCode = status;
        context.Response.ContentType = "application/json";
        return context.Response.WriteAsync(body, context.RequestAborted);
    }

    private async Task ServeAsync(HttpContext context)
    {
        if (context.Request.Path.Value == "/health")
        {
            bool activated = _activated;
            string health = activated
                ? "{\"results\":{}}"
                : "{\"results\":{\"redis\":{\"status\":\"Healthy\"},\"projection-delivery-writer-protocol\":{\"status\":\"Unhealthy\"}}}";
            await RespondAsync(context, activated ? StatusCodes.Status200OK : StatusCodes.Status503ServiceUnavailable, health).ConfigureAwait(false);
            return;
        }

        if (context.Request.Path.Value != "/api/v1/admin/projections/delivery-writer-protocol/activate" || context.Request.Method != HttpMethods.Post)
        {
            await RespondAsync(context, StatusCodes.Status404NotFound, "{}").ConfigureAwait(false);
            return;
        }

        Authorizations.Enqueue(context.Request.Headers.TryGetValue("Authorization", out StringValues header) ? header.ToString() : null);
        using StreamReader reader = new(context.Request.Body, Encoding.UTF8, leaveOpen: true);
        Bodies.Enqueue(await reader.ReadToEndAsync(context.RequestAborted).ConfigureAwait(false));
        if (_hangActivation)
        {
            using CancellationTokenSource stop = CancellationTokenSource.CreateLinkedTokenSource(
                context.RequestAborted, _application.Lifetime.ApplicationStopping);
            try
            {
                await Task.Delay(Timeout.InfiniteTimeSpan, stop.Token).ConfigureAwait(false);
            }
            catch (OperationCanceledException) when (stop.IsCancellationRequested)
            {
                // A timed-out client or a stopping test host must not turn a hung request into success.
                context.Abort();
            }

            return;
        }

        _activated = true;
        await RespondAsync(context, StatusCodes.Status200OK, "{\"status\":\"Activated\"}").ConfigureAwait(false);
    }
}
