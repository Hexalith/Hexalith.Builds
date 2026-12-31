// <copyright file="ToolQualificationFixture.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.ModuleTool.Tests;

using System.Net;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;

using Hexalith.Builds.Tooling.CandidatePolicy;
using Hexalith.Builds.Tooling.TestEnvironment;

using Shouldly;

using Xunit;

/// <summary>Public vectors emitted by the three offline issuers. No private keys are retained.</summary>
internal sealed class ToolQualificationFixture
{
    /// <summary>Gets or sets the separate protected observation provider.</summary>
    internal Func<(byte[] Key, byte[] Envelope)>? Capture { get; set; }

    /// <summary>Gets the host data and authenticated transport responses to mutate.</summary>
    internal JsonNode Vector { get; } = JsonNode.Parse(File.ReadAllBytes(Path.Combine(PlatformManifestTestWorkspace.RepositoryRoot, "test/fixtures/module/tool-qualification-v1.json")))!;

    /// <summary>Gets or sets a value indicating whether the authority redirects.</summary>
    internal bool Redirect { get; set; }

    /// <summary>Gets or sets the candidate's actual Platform gitlink.</summary>
    internal string Platform { get; set; } = new('e', 40);

    /// <summary>Gets the number of fresh publication lookups.</summary>
    internal int Reads { get; private set; }

    /// <summary>Captures the known original and authenticates it before the binaries disappear.</summary>
    /// <param name="gate">Authenticated client.</param>
    /// <param name="directory">Private test directory.</param>
    /// <param name="authority">Optional original authenticated selection and frozen suite.</param>
    /// <returns>The persisted original executor.</returns>
    internal static async Task<ExecutingToolIdentity> CaptureAsync(CandidateGateClient gate, string directory, CandidatePolicyBinding? authority = null)
    {
        string cli = Path.Combine(directory, "Hexalith.Builds.Module.Cli.dll");
        string tooling = Path.Combine(directory, "Hexalith.Builds.Tooling.dll");
        await File.WriteAllTextAsync(cli, "original-cli", TestContext.Current.CancellationToken).ConfigureAwait(true);
        await File.WriteAllTextAsync(tooling, "original-tooling", TestContext.Current.CancellationToken).ConfigureAwait(true);
        ExecutingToolIdentity original = ExecutingToolIdentity.Capture("6.99.1", cli, tooling);
        original.ContentIdentity.ShouldBe("sha256:ac09464fcbaff24c7362c712232124dda71d867ac4ac442bfb1548087cdf0b14");
        authority ??= new("run", "attempt", 1, JsonSerializer.SerializeToElement(new { repository = "Hexalith/Orders", committedRevision = CandidateGateFixture.Merge }), default, default);
        (ToolReferences? references, CandidateSuiteEnrollment? suite) = await ToolQualification.ResolveAsync(gate, original.Version, original.ContentIdentity, new string('f', 40), new string('e', 40), authority, TestContext.Current.CancellationToken).ConfigureAwait(true);
        if (authority.Suite is not null)
        {
            suite.ShouldNotBeNull().EntryIdentities[MemoriesCandidate.Test].ShouldStartWith("sha256:");
            suite.RuntimeConfigSha256.Length.ShouldBe(64);
            suite.DepsSha256.Length.ShouldBe(64);
        }

        _ = references.ShouldNotBeNull();
        File.Delete(cli);
        File.Delete(tooling);
        return JsonSerializer.Deserialize<ExecutingToolIdentity>(JsonSerializer.Serialize(original with { References = references }))!;
    }

    /// <summary>Connects the isolated file store and HTTP observations to the real client.</summary>
    /// <param name="fixture">Signed decision issuer.</param>
    /// <param name="configuration">Independent consumer policy.</param>
    /// <returns>The candidate gate.</returns>
    internal CandidateGateClient Connect(CandidateGateFixture fixture, CandidateGateConfiguration configuration)
    {
        fixture.QualificationApi = Respond;
        return new(fixture.Client, configuration, "fixture-read-token")
        {
            ReadCapture = Capture,
            ConsumerTokenRequestOverride = fixture.Gate.ConsumerTokenRequestOverride,
            QualificationFiles = name => name == "policy.json"
                ? JsonSerializer.SerializeToUtf8Bytes(Vector["policy"])
                : Convert.FromBase64String(Vector["archives"]![Path.GetFileNameWithoutExtension(name)]!.GetValue<string>()),
        };
    }

    private HttpResponseMessage? Respond(string path)
    {
        if (path == "repos/Hexalith/Orders/contents/references/Hexalith.Platform?ref=" + CandidateGateFixture.Merge
            || path == "repos/Hexalith/Hexalith.Memories/contents/references/Hexalith.Platform?ref=" + CandidateGateFixture.Merge)
        {
            return new(HttpStatusCode.OK) { Content = new StringContent(JsonSerializer.Serialize(new { type = "submodule", submodule_git_url = "https://github.com/Hexalith/Hexalith.Platform.git", sha = Platform }), Encoding.UTF8, "application/json") };
        }

        if (path == "repos/Hexalith/Hexalith.Platform/contents/eng/tool-qualification/active.v1.json?ref=main")
        {
            Reads++;
            if (Redirect)
            {
                return new(HttpStatusCode.Redirect);
            }

            byte[] index = JsonSerializer.SerializeToUtf8Bytes(new { schema = "hexalith.tool-publications.v1", records = Vector["records"] });
            return new(HttpStatusCode.OK) { Content = new StringContent(JsonSerializer.Serialize(new { type = "file", encoding = "base64", content = Convert.ToBase64String(index) }), Encoding.UTF8, "application/json") };
        }

        return Vector["api"]![path] is { } result
            ? new(HttpStatusCode.OK) { Content = new StringContent(result.ToJsonString(), Encoding.UTF8, "application/json") }
            : null;
    }
}