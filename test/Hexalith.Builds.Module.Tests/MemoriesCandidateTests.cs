// <copyright file="MemoriesCandidateTests.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.ModuleTool.Tests;

using System.Text.Json;
using System.Xml.Linq;

using Hexalith.Builds.Tooling.CandidatePolicy;
using Hexalith.Builds.Tooling.Runtime;

using Shouldly;

using Xunit;

/// <summary>Protects the named native results before sanitization.</summary>
public sealed class MemoriesCandidateTests
{
    /// <summary>A leading digit from the run ID must never become the tenant's initial.</summary>
    [Fact]
    public void SyntheticTenantUsesAlphabeticInitial()
        => MemoriesCandidate.Tenant("8cecd2ea76e741139eca79c5a7a699ee").ShouldBe("a8cecd2ea76e741139ec");

    /// <summary>A lookalike name alone cannot suppress a real or in-memory load.</summary>
    [Fact]
    public void ActorDispatcherNamesDoNotExemptUnverifiedAssemblies()
    {
        System.Reflection.Assembly entry = typeof(MemoriesCandidateTests).Assembly;
        System.Reflection.Assembly emitted = System.Reflection.Emit.AssemblyBuilder.DefineDynamicAssembly(
            new System.Reflection.AssemblyName("Hexalith.Memories.Server.Actors.ITenantConfigurationActor_.actorV1.disp"),
            System.Reflection.Emit.AssemblyBuilderAccess.RunAndCollect);
        StartupHook.IsGeneratedActorCode(entry, entry).ShouldBeFalse();
        StartupHook.IsGeneratedActorCode(emitted, entry).ShouldBeFalse();
    }

    /// <summary>Requires producer closure even when no consumer loads the unexpected edge.</summary>
    [Fact]
    public void RefusesExtraPackagesAndProjectEdges()
    {
        CandidateArtifactMap map = new(Path.GetTempPath(), "Hexalith.Memories", []);
        foreach (string type in new[] { "project", "package" })
        {
            const string id = "Hexalith.Tenants.Client";
            JsonElement assets = JsonSerializer.SerializeToElement(new
            {
                packageFolders = new Dictionary<string, object> { [map.Cache] = new { } },
                libraries = new Dictionary<string, object> { [id + "/8.2.6"] = new { type } },
            });
            Should.Throw<CandidatePolicyException>(() => CandidateRelease.VerifyProducer(map, MemoriesCandidate.Contracts, assets)).ArtifactId.ShouldBe(id);
        }
    }

    /// <summary>Requires two measured and fully joined executions, including a retained product failure.</summary>
    [Fact]
    public void RequiresMeasuredNativeResults()
    {
        const string type = MemoriesCandidate.Test + ".IngestSearch";
        string entry = Path.Combine(Path.GetTempPath(), MemoriesCandidate.Test + ".dll");
#pragma warning disable S5332
        XNamespace ns = "http://microsoft.com/schemas/VisualStudio/TeamTest/2010";
#pragma warning restore S5332
        XElement definitions = new(ns + "TestDefinitions");
        XElement results = new(ns + "Results");
        XElement counters = new(
            ns + "Counters",
            new XAttribute("total", 2),
            new XAttribute("executed", 2),
            new XAttribute("passed", 2),
            new XAttribute("failed", 0),
            new XAttribute("notExecuted", 0));
        XElement summary = new(ns + "ResultSummary", new XAttribute("outcome", "Completed"), counters);
        XDocument report = new(new XElement(ns + "TestRun", definitions, results, summary));
        foreach (string method in new[] { "FindsAcceptedItem", "RejectsAnonymousSearch" })
        {
            string id = Guid.NewGuid().ToString();
            string execution = Guid.NewGuid().ToString();
            definitions.Add(new XElement(
                ns + "UnitTest",
                new XAttribute("id", id),
                new XElement(ns + "Execution", new XAttribute("id", execution)),
                new XElement(ns + "TestMethod", new XAttribute("className", type), new XAttribute("name", method), new XAttribute("codeBase", entry))));
            results.Add(new XElement(
                ns + "UnitTestResult",
                new XAttribute("testId", id),
                new XAttribute("executionId", execution),
                new XAttribute("testName", type + "." + method),
                new XAttribute("outcome", "Passed")));
        }

        MemoriesCandidate.HasRequiredResults(report, entry).ShouldBeTrue();
        MemoriesCandidate.HasRequiredResults(report, Path.GetFileName(entry)).ShouldBeFalse();
        XElement first = definitions.Descendants(ns + "TestMethod").First();
        first.SetAttributeValue("className", MemoriesCandidate.Test);
        first.SetAttributeValue("name", "IngestSearch.FindsAcceptedItem");
        MemoriesCandidate.HasRequiredResults(report, entry).ShouldBeFalse();
        first.SetAttributeValue("className", type);
        first.SetAttributeValue("name", "FindsAcceptedItem");
        XElement last = results.Elements().Last();
        last.Remove();
        MemoriesCandidate.HasRequiredResults(report, entry).ShouldBeFalse();
        results.Add(new XElement(results.Elements().First()));
        MemoriesCandidate.HasRequiredResults(report, entry).ShouldBeFalse();
        results.Elements().Last().Remove();
        results.Add(last);
        last.SetAttributeValue("outcome", "Failed");
        MemoriesCandidate.HasRequiredResults(report, entry).ShouldBeFalse();
        counters.SetAttributeValue("passed", 1);
        counters.SetAttributeValue("failed", 1);
        summary.SetAttributeValue("outcome", "Failed");
        MemoriesCandidate.HasRequiredResults(report, entry).ShouldBeTrue();
        last.SetAttributeValue("executionId", Guid.NewGuid().ToString());
        MemoriesCandidate.HasRequiredResults(report, entry).ShouldBeFalse();
    }

    /// <summary>Changed task content cannot launch under the private operator invocation.</summary>
    /// <returns>The startup refusal.</returns>
    [Fact]
    public async Task ChangedTaskIsRefusedAsync()
    {
        const string executable = "create-synthetic-tenant";
        CompositionStartupTask task = new("tenants", executable, typeof(MemoriesCandidateTests).Assembly.Location, [])
        {
            ExecutableSha256 = MemoriesCandidate.TenantTaskHash,
        };
        (string? failed, bool expired) = await CompositionStartupTasks.RunAsync([task], DateTimeOffset.UtcNow.AddSeconds(10), TestContext.Current.CancellationToken).ConfigureAwait(true);
        failed.ShouldBe("tenants/" + executable);
        expired.ShouldBeFalse();
    }
}