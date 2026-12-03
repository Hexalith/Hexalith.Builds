// <copyright file="WriterProtocolCutoverTokenTests.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.ModuleTool.Tests;

using System.Security.Cryptography;
using System.Text;
using System.Text.Json;

using Hexalith.Builds.ModuleHosts.AppHost;
using Hexalith.Builds.Tooling.Runtime;

using Microsoft.Extensions.DependencyInjection;

using Shouldly;

using Xunit;

/// <summary>Checks the writer-protocol cutover bearer: the model token source when registered, otherwise the signing key.</summary>
public sealed class WriterProtocolCutoverTokenTests
{
    private const string _signingKey = "0123456789abcdef0123456789abcdef0123456789abcdef";

    /// <summary>Verifies a run without a model token source keeps the HS256 global-administrator bearer.</summary>
    /// <returns>The fallback assertions.</returns>
    [Fact]
    public async Task WithoutTokenSourceTheSigningKeyMintsTheOperatorBearerAsync()
    {
        await using FakeCutoverGateway gateway = await FakeCutoverGateway.StartAsync(TestContext.Current.CancellationToken).ConfigureAwait(true);

        await CompositionWriterProtocolCutover.ActivateAsync(_ => Task.FromResult(gateway.Endpoint), "run-1", _signingKey, null, TimeSpan.FromSeconds(20), TestContext.Current.CancellationToken).ConfigureAwait(true);

        AssertSigningKeyBearer(gateway.Authorizations.ShouldHaveSingleItem());
        gateway.Bodies.ShouldHaveSingleItem().ShouldContain("hexalith-g4-run-run-1");
    }

    /// <summary>Verifies the default AppHost cutover uses the token source the model registered in the application services.</summary>
    /// <returns>The registered-source assertions.</returns>
    [Fact]
    public async Task AppHostCutoverUsesTheRegisteredTokenSourceAsync()
    {
        await using FakeCutoverGateway gateway = await FakeCutoverGateway.StartAsync(TestContext.Current.CancellationToken).ConfigureAwait(true);
        StubTokenSource source = new("platform-operator", _ => Task.FromResult("realm.operator.token"));
        await using ServiceProvider services = new ServiceCollection().AddSingleton<ICompositionOperatorTokenSource>(source).BuildServiceProvider();

        await WriterProtocolCutover.ActivateAsync(services, _ => Task.FromResult(gateway.Endpoint), "run-6", DateTimeOffset.UtcNow.AddSeconds(20), _signingKey, TestContext.Current.CancellationToken).ConfigureAwait(true);

        source.Calls.ShouldBe(1);
        gateway.Authorizations.ShouldHaveSingleItem().ShouldBe("Bearer realm.operator.token");
    }

    /// <summary>Verifies the default AppHost cutover falls back to the signing key when the model registers no token source.</summary>
    /// <returns>The fallback assertions.</returns>
    [Fact]
    public async Task AppHostCutoverWithoutTokenSourceUsesTheSigningKeyAsync()
    {
        await using FakeCutoverGateway gateway = await FakeCutoverGateway.StartAsync(TestContext.Current.CancellationToken).ConfigureAwait(true);
        await using ServiceProvider services = new ServiceCollection().BuildServiceProvider();

        await WriterProtocolCutover.ActivateAsync(services, _ => Task.FromResult(gateway.Endpoint), "run-7", DateTimeOffset.UtcNow.AddSeconds(20), _signingKey, TestContext.Current.CancellationToken).ConfigureAwait(true);

        AssertSigningKeyBearer(gateway.Authorizations.ShouldHaveSingleItem());
    }

    /// <summary>Verifies an issued operator token restores the health status, so a hung activation does not blame the operator.</summary>
    /// <returns>The hung-activation assertions.</returns>
    [Fact]
    public async Task HungActivationAfterAnIssuedTokenReportsTheHealthStatusAsync()
    {
        await using FakeCutoverGateway gateway = await FakeCutoverGateway.StartAsync(TestContext.Current.CancellationToken, hangActivation: true).ConfigureAwait(true);
        StubTokenSource source = new("platform-operator", _ => Task.FromResult("realm.operator.token"));

        TimeoutException failure = await Should.ThrowAsync<TimeoutException>(() => CompositionWriterProtocolCutover.ActivateAsync(
            _ => Task.FromResult(gateway.Endpoint), "run-8", _signingKey, source, TimeSpan.FromSeconds(2), TestContext.Current.CancellationToken)).ConfigureAwait(true);

        source.Calls.ShouldBe(1);
        gateway.Authorizations.ShouldHaveSingleItem().ShouldBe("Bearer realm.operator.token");
        failure.Message.ShouldBe("cutover-timeout;health-HTTP-503");
    }

    /// <summary>Verifies a registered model token source supplies the bearer and the signing key is not used.</summary>
    /// <returns>The model token source assertions.</returns>
    [Fact]
    public async Task RegisteredTokenSourceSuppliesTheOperatorBearerAsync()
    {
        await using FakeCutoverGateway gateway = await FakeCutoverGateway.StartAsync(TestContext.Current.CancellationToken).ConfigureAwait(true);
        StubTokenSource source = new("platform-operator", _ => Task.FromResult("realm.operator.token"));

        await CompositionWriterProtocolCutover.ActivateAsync(_ => Task.FromResult(gateway.Endpoint), "run-2", _signingKey, source, TimeSpan.FromSeconds(20), TestContext.Current.CancellationToken).ConfigureAwait(true);

        source.Calls.ShouldBe(1);
        gateway.Authorizations.ShouldHaveSingleItem().ShouldBe("Bearer realm.operator.token");
    }

    /// <summary>Verifies a refusing token source fails the cutover, names the operator and never falls back to the signing key.</summary>
    /// <param name="refusal">The refusal shape.</param>
    /// <returns>The refusal assertions.</returns>
    [Theory]
    [InlineData("throw")]
    [InlineData("empty")]
    public async Task RefusedOperatorTokenFailsNamedWithoutFallbackAsync(string refusal)
    {
        await using FakeCutoverGateway gateway = await FakeCutoverGateway.StartAsync(TestContext.Current.CancellationToken).ConfigureAwait(true);
        StubTokenSource source = new("platform-operator", _ => refusal == "throw"
            ? Task.FromException<string>(new HttpRequestException("invalid_client"))
            : Task.FromResult(string.Empty));

        InvalidOperationException failure = await Should.ThrowAsync<InvalidOperationException>(() => CompositionWriterProtocolCutover.ActivateAsync(
            _ => Task.FromResult(gateway.Endpoint), "run-3", _signingKey, source, TimeSpan.FromSeconds(20), TestContext.Current.CancellationToken)).ConfigureAwait(true);

        failure.Message.ShouldBe("cutover-operator-token-unavailable;operator=platform-operator");
        gateway.Authorizations.ShouldBeEmpty();
        RunPreparationDiagnostic.SupportSafeStatus(failure, "writer-cutover").ShouldBe("cutover-operator-token-unavailable;operator=platform-operator;stage=writer-cutover");
    }

    /// <summary>Verifies an unavailable operator token expires with the cutover bound and names the operator.</summary>
    /// <returns>The deadline assertions.</returns>
    [Fact]
    public async Task UnavailableOperatorTokenExpiresWithinTheBoundAsync()
    {
        await using FakeCutoverGateway gateway = await FakeCutoverGateway.StartAsync(TestContext.Current.CancellationToken).ConfigureAwait(true);
        StubTokenSource source = new("platform-operator", async token =>
        {
            await Task.Delay(Timeout.InfiniteTimeSpan, token).ConfigureAwait(false);
            return "never";
        });
        System.Diagnostics.Stopwatch elapsed = System.Diagnostics.Stopwatch.StartNew();

        TimeoutException failure = await Should.ThrowAsync<TimeoutException>(() => CompositionWriterProtocolCutover.ActivateAsync(
            _ => Task.FromResult(gateway.Endpoint), "run-4", _signingKey, source, TimeSpan.FromSeconds(2), TestContext.Current.CancellationToken)).ConfigureAwait(true);

        elapsed.Elapsed.ShouldBeLessThan(TimeSpan.FromSeconds(15));
        failure.Message.ShouldBe("cutover-timeout;operator-token-unavailable;operator=platform-operator");
        gateway.Authorizations.ShouldBeEmpty();
        RunPreparationDiagnostic.SupportSafeStatus(failure, "writer-cutover").ShouldBe("cutover-timeout;operator-token-unavailable;operator=platform-operator;stage=writer-cutover");
    }

    /// <summary>Verifies only plain operator identifiers are exported in support-safe statuses.</summary>
    [Fact]
    public void OperatorStatusExportsOnlyPlainIdentifiers()
    {
        CompositionWriterProtocolCutover.OperatorTokenStatus("bad name/../x").ShouldBe("operator-token-unavailable;operator=unnamed");
        CompositionWriterProtocolCutover.IsOperatorTokenFailure("cutover-operator-token-unavailable;operator=platform-operator").ShouldBeTrue();
        CompositionWriterProtocolCutover.IsOperatorTokenFailure("cutover-operator-token-unavailable;operator=secret value").ShouldBeFalse();
        RunPreparationDiagnostic.SupportSafeStatus(new InvalidOperationException("cutover-operator-token-unavailable;operator=a b"), "writer-cutover")
            .ShouldBe("fault-InvalidOperationException;stage=writer-cutover");
    }

    private static void AssertSigningKeyBearer(string? authorization)
    {
        string bearer = authorization.ShouldNotBeNull();
        bearer.ShouldStartWith("Bearer ");
        string[] parts = bearer["Bearer ".Length..].Split('.');
        parts.Length.ShouldBe(3);
        using JsonDocument header = JsonDocument.Parse(Decode(parts[0]));
        header.RootElement.GetProperty("alg").GetString().ShouldBe("HS256");
        using JsonDocument payload = JsonDocument.Parse(Decode(parts[1]));
        payload.RootElement.GetProperty("role").GetString().ShouldBe("GlobalAdministrator");
        payload.RootElement.GetProperty("sub").GetString().ShouldBe("g4-runner-operator");
        string expected = Convert.ToBase64String(HMACSHA256.HashData(Encoding.UTF8.GetBytes(_signingKey), Encoding.ASCII.GetBytes(parts[0] + "." + parts[1])))
            .TrimEnd('=').Replace('+', '-').Replace('/', '_');
        parts[2].ShouldBe(expected);
    }

    private static byte[] Decode(string value)
    {
        string padded = value.Replace('-', '+').Replace('_', '/');
        return Convert.FromBase64String(padded.PadRight(padded.Length + ((4 - (padded.Length % 4)) % 4), '='));
    }

    /// <summary>A model token source double.</summary>
    /// <param name="operatorName">The reported operator name.</param>
    /// <param name="create">The token behavior.</param>
    private sealed class StubTokenSource(string operatorName, Func<CancellationToken, Task<string>> create) : ICompositionOperatorTokenSource
    {
        private int _calls;

        public string OperatorName => operatorName;

        public int Calls => _calls;

        public Task<string> CreateGlobalAdministratorTokenAsync(CancellationToken cancellationToken)
        {
            _ = Interlocked.Increment(ref _calls);
            return create(cancellationToken);
        }
    }
}
