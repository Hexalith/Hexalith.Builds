// <copyright file="CandidateArtifact.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.Tooling.CandidatePolicy;

/// <summary>One assembly required by the independently enrolled consumer workflow.</summary>
/// <param name="Id">Assembly and package ID.</param>
/// <param name="Kind">The v1 artifact kind.</param>
/// <param name="Version">Version selected for the run.</param>
/// <param name="Consumers">Required entry assembly names mapped to their v1 consumer kinds.</param>
/// <param name="Project">Tracked candidate project, absent for released dependencies.</param>
/// <param name="Catalog">Independent released package pin, absent for candidate projects.</param>
public sealed record CandidateArtifact(string Id, string Kind, string Version, IReadOnlyDictionary<string, string> Consumers, string? Project, CandidateCatalogPin? Catalog);
