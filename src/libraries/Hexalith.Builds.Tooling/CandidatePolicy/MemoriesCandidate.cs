// <copyright file="MemoriesCandidate.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.Tooling.CandidatePolicy;

using System.Security.Cryptography;
using System.Text.Json;
using System.Xml.Linq;

using Hexalith.Builds.Tooling.Runtime;
using Hexalith.Builds.Tooling.Workspace;

/// <summary>Limits the active-declaration exception to one authenticated package suite.</summary>
internal static class MemoriesCandidate
{
    /// <summary>Packaged create-synthetic-tenant executable from the enrolled release.</summary>
    public const string TenantTaskHash = "15f26982d2c9a0e63bf58a8a707fd0ac438c638004a4fe6100234d8589e0d374";

    /// <summary>The required Contracts identity.</summary>
    public const string Contracts = "Hexalith.Memories.Contracts";

    /// <summary>The required Telemetry identity.</summary>
    public const string Telemetry = "Hexalith.Memories.AccessTelemetry.Contracts";

    /// <summary>The required Test identity.</summary>
    public const string Test = "Hexalith.Memories.Platform.CandidateTests";

    /// <summary>The required Entry identity.</summary>
    public const string Entry = "tests/" + Test + "/" + Test + ".csproj";

    /// <summary>Creates a 20-character AD-23 identifier with an alphabetic first character.</summary>
    /// <param name="runId">The canonical run identifier.</param>
    /// <returns>The run tenant for this profile only.</returns>
    internal static string Tenant(string runId) => "a" + runId[..19];

    /// <summary>Joins the two exact MTP definitions and executions before report redaction.</summary>
    /// <param name="report">The raw report held by the runner.</param>
    /// <param name="entry">The measured DLL path.</param>
    /// <returns>Whether every required method ran once with a consistent result.</returns>
    internal static bool HasRequiredResults(XDocument report, string entry)
    {
        const string type = Test + ".IngestSearch";
        HashSet<string> required = [type + ".FindsAcceptedItem", type + ".RejectsAnonymousSearch"];

        // The namespace identifies the TRX vocabulary. No request is made.
#pragma warning disable S5332
        XNamespace ns = "http://microsoft.com/schemas/VisualStudio/TeamTest/2010";
#pragma warning restore S5332
        string[] fields = ["total", "executed", "passed", "failed", "notExecuted"];
        XElement? root = report.Root;
        if (root?.Name != ns + "TestRun" || root.Elements(ns + "TestDefinitions").ToArray() is not [var definitions]
            || root.Elements(ns + "Results").ToArray() is not [var results]
            || root.Elements(ns + "ResultSummary").ToArray() is not [var summary]
            || (string?)summary.Attribute("outcome") is not ("Completed" or "Failed") || summary.Elements(ns + "Counters").ToArray() is not [var counters]
            || definitions.Elements().Count() != 2 || results.Elements().Count() != 2
            || !fields.All(key => counters.Attribute(key) is not null))
        {
            return false;
        }

        int failures = results.Elements(ns + "UnitTestResult").Count(row => (string?)row.Attribute("outcome") == "Failed");
        foreach (XAttribute counter in counters.Attributes())
        {
            int value = counter.Name.LocalName switch { "total" or "executed" => 2, "passed" => 2 - failures, "failed" => failures, _ => 0 };
            if (counter.Value != value.ToString(System.Globalization.CultureInfo.InvariantCulture))
            {
                return false;
            }
        }

        if (failures == 0 && (string?)summary.Attribute("outcome") != "Completed")
        {
            return false;
        }

        HashSet<string> ids = [];
        HashSet<string> executions = [];
        foreach (XElement unit in definitions.Elements(ns + "UnitTest"))
        {
            if (unit.Elements(ns + "TestMethod").ToArray() is not [var method] || unit.Elements(ns + "Execution").ToArray() is not [var execution]
                || (string?)method.Attribute("codeBase") != entry || (string?)method.Attribute("className") != type
                || (string?)unit.Attribute("id") is not { Length: > 0 } id || !ids.Add(id)
                || (string?)execution.Attribute("id") is not { Length: > 0 } run || !executions.Add(run))
            {
                return false;
            }

            string name = type + "." + (string?)method.Attribute("name");
            if (!required.Remove(name) || results.Elements(ns + "UnitTestResult").Count(row =>
                (string?)row.Attribute("testId") == id && (string?)row.Attribute("executionId") == run
                && (string?)row.Attribute("testName") == name && (string?)row.Attribute("outcome") is "Passed" or "Failed") != 1)
            {
                return false;
            }
        }

        return required.Count == 0;
    }

    /// <summary>Derives the sole additional private package pin from the verified family.</summary>
    /// <param name="map">Selected candidate mapping.</param>
    /// <param name="pins">Verified package versions.</param>
    /// <exception cref="CandidatePolicyException">The family version differs.</exception>
    internal static void Project(CandidateArtifactMap? map, IDictionary<string, string> pins)
    {
        if (map?.DeclarationBinding is null)
        {
            return;
        }

        if (map.Owner != "Hexalith.Memories" || !pins.TryGetValue(Contracts, out string? version)
            || map.Package(Contracts)?.Version != version || map.Package(Telemetry)?.Version != version
            || (pins.TryGetValue(Telemetry, out string? current) && version != current))
        {
            throw CandidatePolicyException.Artifact(Telemetry);
        }

        pins[Telemetry] = version;
    }

    /// <summary>Hashes the exact owner inputs and the issuer's decision before resolving the dependency closure.</summary>
    /// <param name="mapping">Selected source mapping.</param>
    /// <param name="authority">Authenticated decision.</param>
    /// <param name="suite">Selected package entry.</param>
    /// <param name="inventory">Runner enrollment.</param>
    /// <returns>The immutable attempt binding.</returns>
    /// <exception cref="CandidatePolicyException">The selection differs from the enrolled suite.</exception>
    internal static string Bind(SourceMapping mapping, CandidatePolicyBinding authority, ModuleTestSelection suite, IReadOnlyList<CandidateArtifact> inventory)
    {
        if (mapping is not { Mode: WorkspaceMode.Package, HasGit: true, ActiveModule: "Hexalith.Memories", ManagedAuthority: null }
            || mapping.PlatformIdentity is not { IsPlatformRepository: false, ReleaseTag.Length: > 0, CatalogCommit.Length: > 0 }
            || suite is not { ModuleId: "memories", Name: "platform-candidate", Executor: "mtp", Mode: "package", Entry: Entry }
            || suite is not { ExecutionTimeoutSeconds: 300, StopTimeoutSeconds: 90, DaprRuntimeVersion: null }
            || authority.Candidate.GetProperty("repository").GetString() != "Hexalith/Hexalith.Memories"
            || authority.Candidate.GetProperty("moduleId").GetString() != "memories"
            || authority.Candidate.GetProperty("committedRevision").GetString() != authority.Decision.GetProperty("targetCommit").GetString())
        {
            throw CandidatePolicyException.Artifact(Test, "dedicated-package-suite-required");
        }

        const string serverEntry = "Hexalith.Memories.Server";
        const string domainEntry = "Hexalith.Memories.DomainService";
        const string clockEntry = "Hexalith.Memories.AccessTelemetry.Clock";
        const string telemetryEntry = "Hexalith.Memories.AccessTelemetry";
        const string gatewayEntry = "Hexalith.Builds.Module.EventStoreHost";
        const string readerEntry = "Hexalith.Platform.CatalogBuilder";
        const string clientEntry = "Hexalith.McpCli";
        const string suiteEntry = "Hexalith.Memories.Platform.CandidateTests";
        const string modelEntry = "Hexalith.Builds.Module.AppHost";
        (string Id, string Kind, string[] Entries)[] required =
        [
            ("Hexalith.Memories.Contracts", "contracts", [serverEntry, domainEntry, clockEntry, telemetryEntry, gatewayEntry, readerEntry, clientEntry, suiteEntry, modelEntry]),
            ("Hexalith.Memories.AccessTelemetry.Contracts", "contracts", [serverEntry, clockEntry, telemetryEntry, clientEntry, suiteEntry]),
            ("Hexalith.Memories.Telemetry", "server", [serverEntry, clockEntry, telemetryEntry]),
            ("Hexalith.Memories.ServiceDefaults", "server", [serverEntry, clockEntry, telemetryEntry]),
            ("Hexalith.Memories.EventStore", "server", [serverEntry, domainEntry, gatewayEntry, readerEntry]),
            ("Hexalith.Memories.EventStoreExtensions", "extension", [domainEntry, gatewayEntry, readerEntry]),
            ("Hexalith.Memories.AccessTelemetry.Clock", "service", [clockEntry]),
            ("Hexalith.Memories.AccessTelemetry", "service", [telemetryEntry]),
            ("Hexalith.Memories.DomainService", "service", [domainEntry]),
            ("Hexalith.Memories.Server", "service", [serverEntry]),
            ("Hexalith.Memories.Platform.CandidateTests", "test", [suiteEntry]),
            ("Hexalith.EventStore.Admin.Abstractions", "server", [gatewayEntry]),
            ("Hexalith.EventStore.Aspire", "server", [modelEntry]),
            ("Hexalith.EventStore.Client", "server", [modelEntry, serverEntry, domainEntry, gatewayEntry, readerEntry, clientEntry]),
            ("Hexalith.EventStore.Contracts", "contracts", [modelEntry, serverEntry, domainEntry, gatewayEntry, readerEntry, clientEntry]),
            ("Hexalith.EventStore.DomainService", "server", [modelEntry, serverEntry, domainEntry, gatewayEntry, readerEntry]),
            ("Hexalith.EventStore.Gateway", "server", [gatewayEntry]),
            ("Hexalith.EventStore.Server", "server", [gatewayEntry]),
            ("Hexalith.EventStore.ServiceDefaults", "server", [modelEntry, serverEntry, domainEntry, gatewayEntry, readerEntry]),
            ("Hexalith.McpCli.Abstractions", "other", [clientEntry, readerEntry, gatewayEntry, modelEntry]),
            ("Hexalith.Parties.Contracts", "contracts", [clientEntry]),
            ("Hexalith.Projects.Contracts", "contracts", [clientEntry]),
            ("Hexalith.Tenants.Contracts", "contracts", [modelEntry, readerEntry, gatewayEntry, clientEntry]),
            ("Hexalith.Tenants.Server", "server", [modelEntry, readerEntry, gatewayEntry]),
            ("Hexalith.Commons.UniqueIds", "other", [modelEntry, gatewayEntry, serverEntry, domainEntry]),
        ];
        for (int i = 0; i < required.Length; i++)
        {
            (string id, string kind, string[] entries) = required[i];
            bool active = id.StartsWith(mapping.ActiveModule + ".", StringComparison.Ordinal);
            string? path = id switch { Test => Entry, _ when active => $"src/{id}/{id}.csproj", _ => null };
            if (i >= inventory.Count || inventory[i] is not { } item || item.Id != id || item.Kind != kind
                || item.Project != path || (item.Catalog is null) != active || (active && item.Version != inventory[0].Version)
                || item.Consumers.Count != entries.Length || entries.Any(entry =>
                    item.Consumers.GetValueOrDefault(entry) != entry switch { clientEntry => "mcpcli", suiteEntry => "tests", _ => "composed-host" }))
            {
                throw CandidatePolicyException.Artifact(id, "candidate-build-inventory-required");
            }
        }

        return inventory.Count != required.Length
            ? throw CandidatePolicyException.Artifact(inventory[required.Length].Id)
            : Convert.ToHexStringLower(SHA256.HashData(JsonSerializer.SerializeToUtf8Bytes(new
            {
                authority.RunId,
                authority.AttemptId,
                authority.AttemptSequence,
                authority.Decision,
                authority.Candidate,
                suite.ManifestHash,
                suite.EntryHash,
                suite.Name,
                suite.Entry,
                mapping.PlatformIdentity,
                inventory,
                fixture = "tenants/create-synthetic-tenant",
                taskHash = TenantTaskHash,
            })));
    }
}
