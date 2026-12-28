// <copyright file="CandidateSuiteEnrollment.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.Tooling.CandidatePolicy;

using System.Text.Json;

/// <summary>Exact inputs from the approved Builds workflow, outside the tested checkout.</summary>
/// <param name="Profile">Selected package profile.</param>
/// <param name="Configuration">Effective selector and fixture settings.</param>
/// <param name="ManifestSha256">Original declaration bytes.</param>
/// <param name="ProjectSha256">Original project bytes.</param>
/// <param name="RuntimeConfigSha256">Approved runtime settings.</param>
/// <param name="DepsSha256">Approved dependency manifest.</param>
/// <param name="Sources">Tracked suite sources and effective imports by relative path.</param>
/// <param name="RequiredTestIds">Ordinal nonempty set of fully qualified facts.</param>
/// <param name="ReleasedArchives">Locked SHA-512 package digests.</param>
/// <param name="EntryIdentities">Independently measured support process entry identities.</param>
/// <param name="Images">Released images by resource, with index, manifest and config pins.</param>
public sealed record CandidateSuiteEnrollment(
    JsonElement Profile,
    JsonElement Configuration,
    string ManifestSha256,
    string ProjectSha256,
    string RuntimeConfigSha256,
    string DepsSha256,
    IReadOnlyDictionary<string, string> Sources,
    IReadOnlyList<string> RequiredTestIds,
    IReadOnlyDictionary<string, string> ReleasedArchives,
    IReadOnlyDictionary<string, string> EntryIdentities,
    IReadOnlyDictionary<string, JsonElement> Images);