// <copyright file="CandidateGateClient.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.Tooling.CandidatePolicy;

using System.Globalization;
using System.Net.Http.Headers;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;

using Hexalith.Builds.Tooling.TestEnvironment;

/// <summary>Authenticates GitHub-issued requests and independently refetches their current authority.</summary>
/// <param name="http">The HTTPS transport (replaceable by local HTTP fixtures).</param>
/// <param name="configuration">Trusted host enrollment, independent of request documents.</param>
/// <param name="githubToken">The read-only GitHub API credential.</param>
[System.Diagnostics.CodeAnalysis.SuppressMessage("CodeSmell", "S1075:Refactor your code not to use hardcoded absolute paths or URIs.", Justification = "Public GitHub API and OIDC issuer endpoints are fixed security authorities.")]
public sealed class CandidateGateClient(HttpClient http, CandidateGateConfiguration configuration, string githubToken)
{
    private static readonly HttpClient _transport = new(new HttpClientHandler { AllowAutoRedirect = false, CheckCertificateRevocationList = true }) { BaseAddress = new Uri("https://api.github.com/"), Timeout = TimeSpan.FromSeconds(30) };

    private static readonly System.Text.RegularExpressions.Regex _workflow = new(@"\AHexalith/Hexalith\.Builds/\.github/workflows/candidate-policy\.yml@(?:refs/tags/)?v(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}\z", System.Text.RegularExpressions.RegexOptions.NonBacktracking);

    private static CandidateGateClient? _host;

    /// <summary>Gets the single-use producer capability, delivered before any candidate child starts.</summary>
    internal byte[]? CaptureKey { get; private init; }

    /// <summary>Gets the independent controller transport, available only to the validator.</summary>
    internal Func<(byte[] Key, byte[] Envelope)>? ReadCapture { get; init; }

    /// <summary>Gets the producer observation digest supplied independently to the decision job.</summary>
    internal IReadOnlyDictionary<string, string>? ArtifactContentIdentities => configuration.ArtifactContentIdentities;

    /// <summary>Gets the trusted digest for the current attempt.</summary>
    internal string? ArtifactEvidenceIdentity => configuration.ArtifactEvidenceIdentity;

    /// <summary>Gets a fixture-only replacement for the live consumer OIDC request transport.</summary>
    internal Func<string, CancellationToken, Task<string>>? ConsumerTokenRequestOverride { get; init; }

    /// <summary>Gets the immutable release source verified against the workflow tag.</summary>
    internal string WorkflowCommit => configuration.WorkflowSha;

    /// <summary>Gets the exact enrolled workflow release.</summary>
    internal string WorkflowTag => configuration.WorkflowRef.Split('@')[1].Split('/')[^1];

    /// <summary>Gets the in-process host file provider for isolated transports.</summary>
    internal Func<string, byte[]>? QualificationFiles { get; init; }

    private string? Endpoint { get; init; }

    private string? OidcCredential { get; init; }

    /// <summary>Loads independently provisioned host enrollment and authentication. There is no default enrolled issuer.</summary>
    /// <returns>The authenticated client.</returns>
    /// <exception cref="CandidatePolicyException">A named policy prerequisite is not satisfied.</exception>
    public static CandidateGateClient FromHost()
    {
        try
        {
            if (_host is not null)
            {
                return _host;
            }

            string path = Environment.GetEnvironmentVariable("HEXALITH_CANDIDATE_GATE_CONFIG") ?? throw new CandidatePolicyException("issuer-not-enrolled");
            CandidateGateConfiguration config = Parse(ReadFile(path)).Deserialize<CandidateGateConfiguration>() ?? throw new CandidatePolicyException("issuer-not-enrolled");
            if (Environment.GetEnvironmentVariable("HEXALITH_CANDIDATE_AUTHORITY_PIPE") is { } pipe)
            {
                // A single anonymous pipe, consumed before starting even the first workspace process.
                using FileStream stream = File.OpenRead(pipe);
                byte[] data = new byte[65537];
                int size = stream.ReadAtLeast(data, data.Length, throwOnEndOfStream: false);
                JsonElement credentials = size is > 0 and <= 65536 ? Parse(data[..size]) : throw new CandidatePolicyException("authentication-unavailable");
                return new CandidateGateClient(_transport, config, S(credentials, "GH_TOKEN"))
                {
                    CaptureKey = credentials.TryGetProperty(nameof(CaptureKey), out JsonElement key) ? key.GetBytesFromBase64() : null,
                    ReadCapture = credentials.TryGetProperty("VerificationKey", out JsonElement verify)
                        ? () => (verify.GetBytesFromBase64(), ReadFile(S(credentials, "CapturePath")))
                        : null,
                    Endpoint = S(credentials, "ACTIONS_ID_TOKEN_REQUEST_URL"),
                    OidcCredential = S(credentials, "ACTIONS_ID_TOKEN_REQUEST_TOKEN"),
                };
            }

            string credential = Environment.GetEnvironmentVariable("HEXALITH_CANDIDATE_GITHUB_TOKEN") ?? throw new CandidatePolicyException("authentication-unavailable");
            return new CandidateGateClient(_transport, config, credential)
            {
                Endpoint = Environment.GetEnvironmentVariable("ACTIONS_ID_TOKEN_REQUEST_URL"),
                OidcCredential = Environment.GetEnvironmentVariable("ACTIONS_ID_TOKEN_REQUEST_TOKEN"),
            };
        }
        catch (Exception exception) when (exception is IOException or UnauthorizedAccessException or JsonException or FormatException or InvalidOperationException)
        {
            throw new CandidatePolicyException("issuer-not-enrolled");
        }
    }

    /// <summary>Authenticates a signed issuance and current request/attempt state; saved JSON alone grants no authority.</summary>
    /// <param name="requestPath">The signed request envelope path.</param>
    /// <param name="cancellationToken">The operation cancellation.</param>
    /// <returns>The immutable existing v1 bindings.</returns>
    /// <exception cref="CandidatePolicyException">A named policy prerequisite is not satisfied.</exception>
    public Task<CandidatePolicyBinding> ResolveAsync(string requestPath, CancellationToken cancellationToken = default)
        => ResolveCurrentAsync(requestPath, null, cancellationToken);

    /// <summary>Rechecks a previously validated PR decision at merge. Grants no acceptance on its own.</summary>
    /// <param name="requestPath">Original archived signed issuance.</param>
    /// <param name="validated">The decision the merge authority validated while its job was pending.</param>
    /// <param name="cancellationToken">The operation cancellation.</param>
    /// <returns>Completion only if the exact pair, successful run and attempt still govern.</returns>
    /// <exception cref="ArgumentNullException">The original decision is missing.</exception>
    /// <exception cref="CandidatePolicyException">Authority changed or is unavailable.</exception>
    public async Task RecheckMergeAsync(string requestPath, CandidatePolicyBinding validated, CancellationToken cancellationToken = default)
    {
        ArgumentNullException.ThrowIfNull(validated);
        CandidatePolicyBinding current = await ResolveCurrentAsync(requestPath, validated, cancellationToken).ConfigureAwait(false);
        if (!JsonElement.DeepEquals(current.Decision, validated.Decision))
        {
            throw new CandidatePolicyException("decision-producer-mismatch");
        }
    }

    /// <summary>Checks the actual runner context against authenticated GitHub job observations.</summary>
    /// <param name="binding">The authenticated decision.</param>
    /// <param name="context">The actual runner context.</param>
    /// <param name="cancellationToken">The operation cancellation.</param>
    /// <returns>The completed verification.</returns>
    /// <exception cref="CandidatePolicyException">A named policy prerequisite is not satisfied.</exception>
    /// <exception cref="ArgumentNullException">A required collaborator is absent.</exception>
    public async Task VerifyExecutionAsync(CandidatePolicyBinding binding, JsonElement context, CancellationToken cancellationToken = default)
    {
        ArgumentNullException.ThrowIfNull(binding);
        try
        {
            cancellationToken.ThrowIfCancellationRequested();
            ValidateEnrollment();
            CandidatePolicyValidator.RequireCi(context);
            string repository = S(binding.Candidate, "repository");
            string gateRun = S(binding.Decision, "requestId")[("github:" + repository + ":").Length..];
            if (S(context, "repository") != repository || S(context, "workflowRunId") != gateRun || context.GetProperty("workflowAttempt").GetInt32() != binding.AttemptSequence || S(context, "jobId") != configuration.ConsumerJobId)
            {
                throw new CandidatePolicyException("same-ci-job-required");
            }

            // Possessing an archived issuance and copying CI variables never establishes a live consumer.
            string audience = "hexalith-candidate-consumer-v1:" + Convert.ToHexStringLower(RandomNumberGenerator.GetBytes(32)) + ":" + Hash(Encoding.UTF8.GetBytes(binding.Decision.GetRawText()))[7..];
            string proof = await (ConsumerTokenRequestOverride?.Invoke(audience, cancellationToken) ?? RequestConsumerTokenAsync(audience, cancellationToken)).ConfigureAwait(false);
            JsonElement claims = await AuthenticateAsync(proof, audience, true, cancellationToken).ConfigureAwait(false);
            if (S(claims, "repository") != repository || S(claims, "run_id") != gateRun
                || S(claims, "run_attempt") != binding.AttemptSequence.ToString(CultureInfo.InvariantCulture)
                || S(claims, "workflow_sha") != S(binding.Candidate, "committedRevision") || S(claims, "sha") != S(binding.Candidate, "committedRevision") || S(claims, "runner_environment") != "github-hosted"
                || S(claims, "workflow_ref") != repository + "/" + configuration.CallerWorkflowPath + "@" + S(claims, "ref")
                || S(claims, "event_name") != (S(binding.Decision, "kind") == "pr-merge" ? "pull_request" : "workflow_dispatch")
                || S(claims, "ref") != (S(binding.Decision, "kind") == "pr-merge" ? "refs/pull/" + S(binding.Decision.GetProperty("pr"), "id") + "/merge" : "refs/heads/main"))
            {
                throw new CandidatePolicyException("consumer-authentication-required");
            }

            JsonElement[] jobs = await PagesAsync("repos/" + repository + "/actions/runs/" + gateRun + "/attempts/" + binding.AttemptSequence.ToString(CultureInfo.InvariantCulture) + "/jobs", "jobs", cancellationToken).ConfigureAwait(false);
            JsonElement[] consumers = [.. jobs.Where(job => S(job, "name") == configuration.ConsumerJobName)];
            if (consumers.Length != 1 || !IsApprovedHostedLinuxJob(consumers[0]) || S(consumers[0], "status") != "in_progress"
                || consumers[0].GetProperty("run_id").ToString() != gateRun || consumers[0].GetProperty("run_attempt").GetInt32() != binding.AttemptSequence)
            {
                throw new CandidatePolicyException("github-hosted-linux-required");
            }
        }
        catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
        {
            throw;
        }
        catch (Exception exception) when (exception is HttpRequestException or IOException or UnauthorizedAccessException or JsonException or FormatException or InvalidOperationException or KeyNotFoundException or CryptographicException or ArgumentException or OverflowException or OperationCanceledException)
        {
            throw new CandidatePolicyException("authority-unavailable");
        }
    }

    /// <summary>Consume job capabilities before any Git, build, service or test process can inherit them.</summary>
    internal static void CaptureHost()
    {
        try
        {
            _host = FromHost();
        }
        catch (CandidatePolicyException)
        {
            // The public command reports missing authority through its normal HXP301 path.
        }
        finally
        {
            foreach (string name in new[] { "HEXALITH_CANDIDATE_AUTHORITY_PIPE", "HEXALITH_CANDIDATE_GATE_CONFIG", "HEXALITH_CANDIDATE_GITHUB_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_URL", "GH_TOKEN", "GITHUB_TOKEN", "GITHUB_ENV", "GITHUB_PATH", "GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY", "GITHUB_STATE" })
            {
                Environment.SetEnvironmentVariable(name, null);
            }
        }
    }

    /// <summary>Parses strict JSON without duplicate keys.</summary>
    /// <param name="bytes">Bounded input.</param>
    /// <returns>The validated root.</returns>
    internal static JsonElement Parse(byte[] bytes)
    {
        using JsonDocument document = JsonDocument.Parse(bytes, new JsonDocumentOptions { MaxDepth = 64 });
        CheckKeys(document.RootElement);
        return document.RootElement.Clone();
    }

    /// <summary>Reads separately provisioned host files. No request or environment selects the policy.</summary>
    /// <param name="name">Fixed policy or archive name.</param>
    /// <returns>Bounded host file bytes.</returns>
    internal byte[] ReadQualification(string name)
        => QualificationFiles?.Invoke(name) ?? ReadFile(Path.Combine("/etc/hexalith/tool-qualification", name));

    /// <summary>Obtains a fresh bounded authenticated observation through the fixed GitHub transport.</summary>
    /// <param name="path">Relative API path.</param>
    /// <param name="token">Operation cancellation.</param>
    /// <returns>The observed document.</returns>
    internal Task<JsonElement> ObservationAsync(string path, CancellationToken token) => GetAsync(path, token);

    private static bool IsApprovedHostedLinuxJob(JsonElement job)
    {
        // The approved consumer workflow requests runs-on: ubuntu-latest. GitHub reports that requested
        // image label here, rather than a generic OS label. Exact matching also excludes self-hosted labels.
        JsonElement labels = job.GetProperty("labels");
        return S(job, "runner_group_name") == "GitHub Actions" && labels.GetArrayLength() == 1
            && labels[0].GetString() == "ubuntu-latest";
    }

    private static byte[] ReadFile(string path)
    {
        using FileStream file = Runtime.SelectedNativeTestReport.OpenWithoutBlocking(path);
        if (!file.CanSeek || file.Length is <= 0 or > 1024 * 1024)
        {
            throw new CandidatePolicyException("request-unreadable");
        }

        byte[] bytes = new byte[checked((int)file.Length)];
        file.ReadExactly(bytes);
        return bytes;
    }

    private static void CheckKeys(JsonElement value)
    {
        if (value.ValueKind == JsonValueKind.Object)
        {
            HashSet<string> keys = [with(StringComparer.Ordinal)];
            foreach (JsonProperty property in value.EnumerateObject())
            {
                if (!keys.Add(property.Name))
                {
                    throw new CandidatePolicyException("duplicate-request-field");
                }

                CheckKeys(property.Value);
            }
        }
        else if (value.ValueKind == JsonValueKind.Array)
        {
            foreach (JsonElement item in value.EnumerateArray())
            {
                CheckKeys(item);
            }
        }
    }

    private static string S(JsonElement value, string property) => value.GetProperty(property).GetString() ?? throw new CandidatePolicyException("authority-unavailable");

    private static string Hash(byte[] bytes) => "sha256:" + Convert.ToHexStringLower(SHA256.HashData(bytes));

    private static byte[] Decode(string value) => Convert.FromBase64String(value.Replace('-', '+').Replace('_', '/') + new string('=', (4 - (value.Length % 4)) % 4));

    private static bool Commit(string value) => value.Length is 40 or 64 && value.All(char.IsAsciiHexDigit);

    private static bool Repository(string value) => value.Split('/') is { Length: 2 } parts && parts.All(part => part.Length > 0 && part.All(character => char.IsAsciiLetterOrDigit(character) || character is '_' or '.' or '-'));

    private async Task<CandidatePolicyBinding> ResolveCurrentAsync(string requestPath, CandidatePolicyBinding? merge, CancellationToken cancellationToken)
    {
        try
        {
            ValidateEnrollment();

            JsonElement envelope = Parse(ReadFile(requestPath));
            byte[] payloadBytes = Convert.FromBase64String(S(envelope, "payload"));
            JsonElement payload = Parse(payloadBytes);
            string token = S(envelope, "token");
            JsonElement claims = await AuthenticateAsync(token, "hexalith-candidate-v1:" + Hash(payloadBytes)[7..], false, cancellationToken).ConfigureAwait(false);
            string repository = S(payload, "repository");
            if (!Repository(repository) || repository != configuration.Repository || S(payload, "moduleId") != configuration.ModuleId
                || S(payload, "policyId") != TestEnvironmentContractReader.PolicyId || S(claims, "repository") != repository)
            {
                throw new CandidatePolicyException("policy-or-repository-mismatch");
            }

            string gateRun = S(claims, "run_id");
            int sequence = int.Parse(S(claims, "run_attempt"), NumberStyles.None, CultureInfo.InvariantCulture);
            if (!gateRun.All(char.IsAsciiDigit) || sequence <= 0 || payload.GetProperty("attemptSequence").GetInt32() != sequence
                || S(payload, "gateRunId") != gateRun || !Runtime.CompositionRunPlanFactory.IsRunId(S(payload, "runId"))
                || !Runtime.CompositionRunPlanFactory.IsRunId(S(payload, "attemptId")) || S(payload, "runId") == S(payload, "attemptId"))
            {
                throw new CandidatePolicyException("producer-mismatch");
            }

            string prefix = "repos/" + repository;
            JsonElement run = await GetAsync(prefix + "/actions/runs/" + gateRun, cancellationToken).ConfigureAwait(false);
            if (S(run.GetProperty("repository"), "full_name") != repository || run.GetProperty("id").ToString() != gateRun
                || run.GetProperty("run_attempt").GetInt32() != sequence)
            {
                throw new CandidatePolicyException("latest-issued-attempt-required");
            }

            if (S(run, "path") != configuration.CallerWorkflowPath
                || S(claims, "workflow_ref") != repository + "/" + configuration.CallerWorkflowPath + "@" + S(claims, "ref")
                || S(claims, "workflow_sha") != S(payload, "targetCommit") || !Commit(S(claims, "workflow_sha")))
            {
                throw new CandidatePolicyException("issuer-workflow-mismatch");
            }

            if (S(run, "event") != S(claims, "event_name"))
            {
                throw new CandidatePolicyException("github-event-binding-mismatch");
            }

            // The API run head is H for pull_request; the signed workflow SHA identifies the executed caller source.
            JsonElement workflow = await GetAsync(prefix + "/contents/" + configuration.CallerWorkflowPath + "?ref=" + S(claims, "workflow_sha"), cancellationToken).ConfigureAwait(false);
            if (S(workflow, "encoding") != "base64" || Hash(Convert.FromBase64String(S(workflow, "content"))) != configuration.CallerContentIdentity)
            {
                throw new CandidatePolicyException("issuer-workflow-mismatch");
            }

            await VerifyReleaseAsync(cancellationToken).ConfigureAwait(false);
            await VerifyApprovalAsync(prefix, gateRun, sequence, payload, claims, merge is not null, cancellationToken).ConfigureAwait(false);

            string kind = S(payload, "kind");
            if (merge is not null && kind != "pr-merge")
            {
                throw new CandidatePolicyException("pr-binding-mismatch");
            }

            string target = S(payload, "targetCommit");
            if (!Commit(target))
            {
                throw new CandidatePolicyException("committed-candidate-required");
            }

            JsonElement commit = await GetAsync(prefix + "/git/commits/" + target, cancellationToken).ConfigureAwait(false);
            if (S(commit, "sha") != target)
            {
                throw new CandidatePolicyException("committed-candidate-required");
            }

            if (kind == "pr-merge")
            {
                JsonElement pr = payload.GetProperty("pr");
                string number = S(pr, "id");
                if (!configuration.PullRequests || run.GetProperty("pull_requests").GetArrayLength() != 1 || !number.All(char.IsAsciiDigit) || number.Length == 0 || S(run, "event") != "pull_request"
                    || !run.GetProperty("pull_requests").EnumerateArray().Any(item => item.GetProperty("number").ToString() == number))
                {
                    throw new CandidatePolicyException("pr-binding-mismatch");
                }

                JsonElement current = await GetAsync(prefix + "/pulls/" + number, cancellationToken).ConfigureAwait(false);
                if (S(current, "state") != "open" || current.GetProperty("merged").GetBoolean())
                {
                    throw new CandidatePolicyException("request-not-pending");
                }

                string epoch = S(current, "created_at");
                foreach (JsonElement item in (await PagesAsync(prefix + "/issues/" + number + "/events", null, cancellationToken).ConfigureAwait(false)).Where(item => S(item, "event") is "reopened" or "base_ref_changed"))
                {
                    epoch = item.GetProperty("id").ToString();
                    if (item.GetProperty("created_at").GetDateTimeOffset() >= run.GetProperty("created_at").GetDateTimeOffset())
                    {
                        throw new CandidatePolicyException("fresh-request-required");
                    }
                }

                if (epoch != S(payload, "epoch"))
                {
                    throw new CandidatePolicyException("fresh-request-required");
                }

                JsonElement currentBase = current.GetProperty("base");
                JsonElement baseRef = await GetAsync(prefix + "/git/ref/heads/" + Uri.EscapeDataString(S(currentBase, "ref")), cancellationToken).ConfigureAwait(false);
                string[] parents = [.. commit.GetProperty("parents").EnumerateArray().Select(parent => S(parent, "sha"))];
                JsonElement originalPr = run.GetProperty("pull_requests").EnumerateArray().Single(item => item.GetProperty("number").ToString() == number);

                // GitHub signs the pull_request merge context M, while the workflow-run API identifies its head H.
                if (S(claims, "sha") != target || S(claims, "ref") != "refs/pull/" + number + "/merge"
                    || S(run, "head_sha") != S(pr, "headCommit") || S(originalPr.GetProperty("head"), "sha") != S(pr, "headCommit")
                    || S(originalPr.GetProperty("base"), "sha") != S(pr, "baseCommit") || S(current.GetProperty("head"), "sha") != S(pr, "headCommit") || S(currentBase, "sha") != S(pr, "baseCommit")
                    || S(baseRef.GetProperty("object"), "sha") != S(pr, "baseCommit") || S(current, "merge_commit_sha") != target
                    || S(pr, "mergeResultCommit") != target || parents.Length != 2 || parents[0] != S(pr, "baseCommit") || parents[1] != S(pr, "headCommit"))
                {
                    throw new CandidatePolicyException("pr-binding-mismatch");
                }

                JsonElement[] candidates = await PagesAsync(prefix + "/actions/workflows/" + run.GetProperty("workflow_id").ToString() + "/runs?event=pull_request&created=" + Uri.EscapeDataString(">=" + S(run, "created_at")), "workflow_runs", cancellationToken).ConfigureAwait(false);
                if (candidates.Count(item => item.GetProperty("id").ToString() == gateRun
                    && item.GetProperty("run_attempt").GetInt32() == sequence
                    && item.GetProperty("run_number").GetInt64() == run.GetProperty("run_number").GetInt64()
                    && item.GetProperty("pull_requests").GetArrayLength() == 1
                    && item.GetProperty("pull_requests")[0].GetProperty("number").ToString() == number) != 1)
                {
                    throw new CandidatePolicyException("authority-pagination-incomplete");
                }

                if (candidates.Any(newer => newer.GetProperty("run_number").GetInt64() > run.GetProperty("run_number").GetInt64()
                    && (newer.GetProperty("pull_requests").GetArrayLength() != 1 || newer.GetProperty("pull_requests")[0].GetProperty("number").ToString() == number)))
                {
                    throw new CandidatePolicyException("latest-issued-attempt-required");
                }
            }
            else if (kind != "release" || run.GetProperty("actor").GetProperty("id").GetInt64() != configuration.ReleaseActorId
                || S(claims, "actor_id") != configuration.ReleaseActorId.ToString(CultureInfo.InvariantCulture) || S(run, "event") != "workflow_dispatch" || S(run, "head_sha") != target || S(claims, "sha") != target
                || S(claims, "ref") != "refs/heads/main" || S(run, "head_branch") != "main")
            {
                throw new CandidatePolicyException("release-authority-mismatch");
            }

            if (kind == "release" && S(run, "status") == "completed")
            {
                throw new CandidatePolicyException("request-not-pending");
            }

            // Re-read after the multi-call observation so a concurrent rerun cannot retain an old attempt.
            JsonElement refreshed = await GetAsync(prefix + "/actions/runs/" + gateRun, cancellationToken).ConfigureAwait(false);
            if (refreshed.GetProperty("run_attempt").GetInt32() != sequence)
            {
                throw new CandidatePolicyException("latest-issued-attempt-required");
            }

            if (kind == "release" && S(refreshed, "status") == "completed")
            {
                throw new CandidatePolicyException("request-not-pending");
            }

            string requiredStatus = merge is null ? "in_progress" : "completed";
            if (S(refreshed, "status") != requiredStatus || S(run, "status") != requiredStatus
                || (merge is not null && (S(run, "conclusion") != "success" || S(refreshed, "conclusion") != "success"))
                || S(refreshed, "event") != S(run, "event") || S(refreshed, "head_sha") != S(run, "head_sha")
                || refreshed.GetProperty("id").ToString() != gateRun || S(refreshed, "path") != configuration.CallerWorkflowPath)
            {
                throw new CandidatePolicyException("attempt-not-successful");
            }

            string requestId = "github:" + repository + ":" + gateRun;
            JsonObject candidate = new()
            {
                ["state"] = "populated",
                ["classification"] = "candidate",
                ["repository"] = repository,
                ["moduleId"] = S(payload, "moduleId"),
                ["committedRevision"] = target,
            };
            JsonObject decision = new()
            {
                ["state"] = "populated",
                ["requestId"] = requestId,
                ["issuer"] = JsonSerializer.SerializeToNode(new { id = configuration.WorkflowRef, authenticationReference = Hash(Encoding.UTF8.GetBytes(token)) }),
                ["repository"] = repository,
                ["moduleId"] = S(payload, "moduleId"),
                ["policyId"] = TestEnvironmentContractReader.PolicyId,
                ["kind"] = kind,
                ["targetCommit"] = target,
                ["requestState"] = "pending",
                ["producingRunId"] = S(payload, "runId"),
                ["producingAttemptId"] = S(payload, "attemptId"),
                ["attemptSequence"] = sequence,
            };
            if (kind == "pr-merge")
            {
                candidate["pr"] = JsonNode.Parse(payload.GetProperty("pr").GetRawText());
                decision["pr"] = candidate["pr"]!.DeepClone();
            }

            return new CandidatePolicyBinding(S(payload, "runId"), S(payload, "attemptId"), sequence, JsonSerializer.SerializeToElement(candidate), JsonSerializer.SerializeToElement(decision), JsonSerializer.SerializeToElement(new { state = "populated", producingRunId = S(payload, "runId"), producingDecisionId = requestId, reuseAllowed = false, sourceRunIds = Array.Empty<string>(), sourceDecisionIds = Array.Empty<string>() }))
            {
                Artifacts = configuration.Artifacts,
                Suite = configuration.Suite,
            };
        }
        catch (CandidatePolicyException)
        {
            throw;
        }
        catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
        {
            throw;
        }
        catch (Exception exception) when (exception is HttpRequestException or IOException or UnauthorizedAccessException or JsonException or FormatException or InvalidOperationException or KeyNotFoundException or CryptographicException or ArgumentException or OverflowException or OperationCanceledException)
        {
            throw new CandidatePolicyException("authority-unavailable");
        }
    }

    private async Task VerifyReleaseAsync(CancellationToken token)
    {
        const string Root = "repos/Hexalith/Hexalith.Builds/";
        string tag = configuration.WorkflowRef.Split('@')[1].Split('/')[^1];
        JsonElement release = await GetAsync(Root + "releases/tags/" + tag, token).ConfigureAwait(false);
        JsonElement reference = (await GetAsync(Root + "git/ref/tags/" + tag, token).ConfigureAwait(false)).GetProperty("object");
        if (S(reference, "type") == "tag" && Commit(S(reference, "sha")))
        {
            reference = (await GetAsync(Root + "git/tags/" + S(reference, "sha"), token).ConfigureAwait(false)).GetProperty("object");
        }

        if (!release.GetProperty("immutable").GetBoolean() || release.GetProperty("draft").GetBoolean()
            || release.GetProperty("prerelease").GetBoolean() || S(release, "tag_name") != tag
            || S(reference, "type") != "commit" || S(reference, "sha") != configuration.WorkflowSha)
        {
            throw new CandidatePolicyException("issuer-workflow-mismatch");
        }
    }

    private async Task VerifyApprovalAsync(string prefix, string run, int sequence, JsonElement payload, JsonElement claims, bool merging, CancellationToken token)
    {
        string attempt = sequence.ToString(CultureInfo.InvariantCulture);
        string root = prefix + "/actions/runs/" + run;
        JsonElement environment = await GetAsync(prefix + "/environments/" + configuration.Environment, token).ConfigureAwait(false);
        long environmentId = payload.GetProperty("environmentId").GetInt64();
        JsonElement[] rules = [.. environment.GetProperty("protection_rules").EnumerateArray().Where(rule => S(rule, "type") == "required_reviewers")];
        if (environmentId <= 0 || environment.GetProperty("id").GetInt64() != environmentId || S(environment, "name") != configuration.Environment
            || environment.GetProperty("can_admins_bypass").GetBoolean() || rules.Length != 1
            || rules[0].GetProperty("reviewers").GetArrayLength() != 1 || S(rules[0].GetProperty("reviewers")[0], "type") != "User"
            || rules[0].GetProperty("reviewers")[0].GetProperty("reviewer").GetProperty("id").GetInt64() != configuration.ReviewerId)
        {
            throw new CandidatePolicyException("approval-unavailable");
        }

        JsonElement policy = environment.GetProperty("deployment_branch_policy");
        JsonElement branches = await GetAsync(prefix + "/environments/candidate-policy/deployment-branch-policies?per_page=100", token).ConfigureAwait(false);
        JsonElement ruleset = branches.GetProperty("branch_policies");
        HashSet<string> allowed = [with(StringComparer.Ordinal), "main"];
        if (configuration.PullRequests)
        {
            _ = allowed.Add("refs/pull/*/merge");
        }

        if (policy.GetProperty("protected_branches").GetBoolean() || !policy.GetProperty("custom_branch_policies").GetBoolean()
            || branches.GetProperty("total_count").GetInt32() != allowed.Count || ruleset.GetArrayLength() != allowed.Count
            || ruleset.EnumerateArray().Any(rule => S(rule, "type") != "branch") || !allowed.SetEquals(ruleset.EnumerateArray().Select(rule => S(rule, "name"))))
        {
            throw new CandidatePolicyException("approval-unavailable");
        }

        JsonElement reviews = await GetAsync(root + "/approvals", token).ConfigureAwait(false);
        JsonElement[] applicable = [.. reviews.EnumerateArray().Where(r => r.GetProperty("environments").EnumerateArray().Any(e => S(e, "name") == configuration.Environment))];
        if (applicable.Count(r => S(r, "comment") == "candidate-policy " + run + "/" + attempt) != 1
            || applicable.Any(r => S(r, "state") != "approved" || r.GetProperty("user").GetProperty("id").GetInt64() != configuration.ReviewerId
                || r.GetProperty("environments").GetArrayLength() != 1 || r.GetProperty("environments")[0].GetProperty("id").GetInt64() != environmentId))
        {
            throw new CandidatePolicyException("approval-unavailable");
        }

        JsonElement[] jobs = await PagesAsync(root + "/attempts/" + attempt + "/jobs", "jobs", token).ConfigureAwait(false);
        JsonElement[] issuers = [.. jobs.Where(job => S(job, "name") == "issuer / issue")];
        if (merging)
        {
            JsonElement[] consumers = [.. jobs.Where(job => S(job, "name") == configuration.ConsumerJobName)];
            if (consumers.Length != 1 || !IsApprovedHostedLinuxJob(consumers[0]) || S(consumers[0], "status") != "completed"
                || S(consumers[0], "conclusion") != "success" || consumers[0].GetProperty("run_id").ToString() != run
                || consumers[0].GetProperty("run_attempt").GetInt32() != sequence)
            {
                throw new CandidatePolicyException("attempt-not-successful");
            }
        }

        long id = payload.GetProperty("issuerJobId").GetInt64();
        long deploymentId = payload.GetProperty("deploymentId").GetInt64();
        string link = string.Create(CultureInfo.InvariantCulture, $"https://github.com/{configuration.Repository}/actions/runs/{run}/job/{id}");
        DateTimeOffset issued = DateTimeOffset.FromUnixTimeSeconds(claims.GetProperty("iat").GetInt64());
        if (issuers.Length != 1 || id <= 0 || deploymentId <= 0 || issuers[0].GetProperty("id").GetInt64() != id
            || issuers[0].GetProperty("run_id").ToString() != run || issuers[0].GetProperty("run_attempt").GetInt32() != sequence
            || !IsApprovedHostedLinuxJob(issuers[0]) || S(issuers[0], "html_url") != link
            || S(issuers[0], "status") != "completed" || S(issuers[0], "conclusion") != "success"
            || issued < issuers[0].GetProperty("started_at").GetDateTimeOffset() || issued > issuers[0].GetProperty("completed_at").GetDateTimeOffset())
        {
            throw new CandidatePolicyException("approval-unavailable");
        }

        string path = prefix + "/deployments/" + deploymentId.ToString(CultureInfo.InvariantCulture);
        JsonElement deployment = await GetAsync(path, token).ConfigureAwait(false);
        JsonElement statuses = await GetAsync(path + "/statuses?per_page=100", token).ConfigureAwait(false);
        if (deployment.GetProperty("id").GetInt64() != deploymentId || S(deployment, "environment") != configuration.Environment
            || S(deployment, "sha") != S(payload, "targetCommit") || statuses.GetArrayLength() is 0 or >= 100
            || S(statuses[0], "log_url") != link || S(statuses[0], "state") != "success")
        {
            throw new CandidatePolicyException("approval-unavailable");
        }
    }

    private void ValidateEnrollment()
    {
        if (configuration is null || string.IsNullOrWhiteSpace(githubToken)
            || string.IsNullOrWhiteSpace(configuration.WorkflowRef) || string.IsNullOrWhiteSpace(configuration.WorkflowSha)
            || string.IsNullOrWhiteSpace(configuration.Environment) || string.IsNullOrWhiteSpace(configuration.CallerWorkflowPath)
            || string.IsNullOrWhiteSpace(configuration.CallerContentIdentity) || string.IsNullOrWhiteSpace(configuration.ConsumerJobId)
            || string.IsNullOrWhiteSpace(configuration.ConsumerJobName)
            || configuration.Repository is null || string.IsNullOrWhiteSpace(configuration.ModuleId) || configuration.ReviewerId <= 0 || configuration.ReleaseActorId <= 0
            || configuration.ConsumerJobId != "integration" || configuration.ConsumerJobName != "consumer / integration"
            || !_workflow.IsMatch(configuration.WorkflowRef)
            || !Commit(configuration.WorkflowSha) || configuration.WorkflowSha.Any(char.IsAsciiLetterUpper)
            || configuration.CallerContentIdentity.Length != 71 || !configuration.CallerContentIdentity.StartsWith("sha256:", StringComparison.Ordinal)
            || !configuration.CallerContentIdentity[7..].All(character => char.IsAsciiHexDigit(character) && !char.IsAsciiLetterUpper(character))
            || configuration.CallerWorkflowPath != ".github/workflows/candidate.yml"
            || configuration.Environment != "candidate-policy")
        {
            throw new CandidatePolicyException("issuer-not-enrolled");
        }
    }

    private async Task<string> RequestConsumerTokenAsync(string audience, CancellationToken cancellationToken)
    {
        string? url = Endpoint;
        string? credential = OidcCredential;
        if (string.IsNullOrWhiteSpace(credential) || !Uri.TryCreate(url, UriKind.Absolute, out Uri? endpoint) || endpoint.Scheme != "https"
            || endpoint.UserInfo.Length != 0 || !(endpoint.Host.EndsWith(".actions.githubusercontent.com", StringComparison.Ordinal) || endpoint.Host.EndsWith(".githubapp.com", StringComparison.Ordinal)))
        {
            throw new CandidatePolicyException("consumer-authentication-required");
        }

        JsonElement response = await GetAsync(endpoint.AbsoluteUri + (endpoint.Query.Length > 0 ? "&" : "?") + "audience=" + Uri.EscapeDataString(audience), cancellationToken, authenticated: false, bearerToken: credential).ConfigureAwait(false);
        return S(response, "value");
    }

    private async Task<JsonElement> AuthenticateAsync(string token, string expectedAudience, bool consumer, CancellationToken cancellationToken)
    {
        string[] parts = token.Split('.');
        if (parts.Length != 3)
        {
            throw new CandidatePolicyException("issuer-authentication-required");
        }

        JsonElement header = Parse(Decode(parts[0]));
        JsonElement claims = Parse(Decode(parts[1]));
        JsonElement jwks = await GetAsync("https://token.actions.githubusercontent.com/.well-known/jwks", cancellationToken, authenticated: false).ConfigureAwait(false);
        JsonElement[] matchingKeys = [.. jwks.GetProperty("keys").EnumerateArray().Where(item => S(item, "kid") == S(header, "kid"))];
        if (matchingKeys.Length != 1 || S(matchingKeys[0], "kty") != "RSA"
            || !matchingKeys[0].TryGetProperty("n", out JsonElement modulus) || modulus.ValueKind != JsonValueKind.String
            || !matchingKeys[0].TryGetProperty("e", out JsonElement exponent) || exponent.ValueKind != JsonValueKind.String)
        {
            throw new CandidatePolicyException("issuer-authentication-required");
        }

        JsonElement key = matchingKeys[0];
        using RSA rsa = RSA.Create();
        bool signatureValid;
        try
        {
            rsa.ImportParameters(new RSAParameters { Modulus = Decode(S(key, "n")), Exponent = Decode(S(key, "e")) });
            signatureValid = rsa.VerifyData(Encoding.ASCII.GetBytes(parts[0] + "." + parts[1]), Decode(parts[2]), HashAlgorithmName.SHA256, RSASignaturePadding.Pkcs1);
        }
        catch (Exception exception) when (exception is FormatException or CryptographicException or ArgumentException)
        {
            throw new CandidatePolicyException("issuer-authentication-required");
        }

        if (S(header, "alg") != "RS256" || S(key, "kty") != "RSA" || !signatureValid
            || S(claims, "iss") != "https://token.actions.githubusercontent.com" || S(claims, "aud") != expectedAudience
            || S(claims, "job_workflow_ref") != (consumer ? configuration.WorkflowRef.Replace("/candidate-policy.yml@", "/candidate-consumer.yml@", StringComparison.Ordinal) : configuration.WorkflowRef)
            || S(claims, "job_workflow_sha") != configuration.WorkflowSha || (!consumer && S(claims, "environment") != configuration.Environment)
            || (!consumer && S(claims, "runner_environment") != "github-hosted")
            || (key.TryGetProperty("use", out JsonElement use) && use.GetString() != "sig")
            || (key.TryGetProperty("alg", out JsonElement algorithm) && algorithm.GetString() != "RS256")
            || claims.GetProperty("nbf").GetInt64() > claims.GetProperty("iat").GetInt64()
            || claims.GetProperty("iat").GetInt64() > DateTimeOffset.UtcNow.ToUnixTimeSeconds()
            || claims.GetProperty("exp").GetInt64() > claims.GetProperty("iat").GetInt64() + 600
            || claims.GetProperty("exp").GetInt64() <= claims.GetProperty("iat").GetInt64()
            || (consumer && (claims.GetProperty("exp").GetInt64() <= DateTimeOffset.UtcNow.ToUnixTimeSeconds()
                || claims.GetProperty("iat").GetInt64() < DateTimeOffset.UtcNow.ToUnixTimeSeconds() - 60)))
        {
            throw new CandidatePolicyException("issuer-authentication-required");
        }

        // This is an archived issuance attestation, never a bearer access credential. Current state is always fetched afresh.
        return claims;
    }

    private async Task<JsonElement[]> PagesAsync(string path, string? collection, CancellationToken cancellationToken)
    {
        List<JsonElement> items = [];
        int? totalCount = null;
        HashSet<long> runIds = [];
        bool filteredRuns = collection == "workflow_runs";
        int pageSize = filteredRuns ? 30 : 100;
        for (int page = 1; page <= 100; page++)
        {
            JsonElement response = await GetAsync(path + (path.Contains('?', StringComparison.Ordinal) ? "&" : "?") + "per_page=" + pageSize.ToString(CultureInfo.InvariantCulture) + "&page=" + page.ToString(CultureInfo.InvariantCulture), cancellationToken).ConfigureAwait(false);
            JsonElement array = collection is null ? response : response.GetProperty(collection);
            if (collection is not null)
            {
                if (!response.TryGetProperty("total_count", out JsonElement count) || count.ValueKind != JsonValueKind.Number || !count.TryGetInt32(out int observedTotal) || observedTotal < 0 || observedTotal >= 1000
                    || (totalCount is not null && totalCount != observedTotal) || array.GetArrayLength() > pageSize)
                {
                    throw new CandidatePolicyException("authority-pagination-incomplete");
                }

                totalCount = observedTotal;
                foreach (JsonElement run in array.EnumerateArray())
                {
                    if (!run.TryGetProperty("id", out JsonElement identity) || !identity.TryGetInt64(out long id) || id <= 0 || !runIds.Add(id))
                    {
                        throw new CandidatePolicyException("authority-pagination-incomplete");
                    }
                }
            }

            items.AddRange(array.EnumerateArray());
            if (array.GetArrayLength() < pageSize)
            {
                return collection is not null && items.Count != totalCount ? throw new CandidatePolicyException("authority-pagination-incomplete") : [.. items];
            }
        }

        throw new CandidatePolicyException("authority-pagination-incomplete");
    }

    private async Task<JsonElement> GetAsync(string path, CancellationToken cancellationToken, bool authenticated = true, string? bearerToken = null)
    {
        using HttpRequestMessage request = new(HttpMethod.Get, path);
        request.Headers.UserAgent.ParseAdd("hexalith-candidate-policy/1");
        request.Headers.CacheControl = new CacheControlHeaderValue { NoCache = true, NoStore = true };
        if (authenticated)
        {
            request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", githubToken);
            request.Headers.Add("X-GitHub-Api-Version", "2022-11-28");
        }

        if (bearerToken is not null)
        {
            request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", bearerToken);
        }

        using HttpResponseMessage response = await http.SendAsync(request, HttpCompletionOption.ResponseHeadersRead, cancellationToken).ConfigureAwait(false);
        _ = response.EnsureSuccessStatusCode();
        Stream stream = await response.Content.ReadAsStreamAsync(cancellationToken).ConfigureAwait(false);
        await using System.Runtime.CompilerServices.ConfiguredAsyncDisposable streamLifetime = stream.ConfigureAwait(false);
        MemoryStream buffer = new();
        await using System.Runtime.CompilerServices.ConfiguredAsyncDisposable bufferLifetime = buffer.ConfigureAwait(false);
        byte[] chunk = new byte[8192];
        int read;
        while ((read = await stream.ReadAsync(chunk, cancellationToken).ConfigureAwait(false)) > 0)
        {
            if (buffer.Length + read > 1024 * 1024)
            {
                throw new CandidatePolicyException("authority-response-too-large");
            }

            await buffer.WriteAsync(chunk.AsMemory(0, read), cancellationToken).ConfigureAwait(false);
        }

        return Parse(buffer.ToArray());
    }
}