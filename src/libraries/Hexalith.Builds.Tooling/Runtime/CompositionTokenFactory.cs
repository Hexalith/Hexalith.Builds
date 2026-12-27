// <copyright file="CompositionTokenFactory.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.Tooling.Runtime;

using System.Security.Cryptography;
using System.Text;
using System.Text.Json;

/// <summary>
/// Mints short-lived HS256 development tokens from the per-run signing key, in memory only.
/// </summary>
public static class CompositionTokenFactory
{
    /// <summary>
    /// Creates a signed token retaining legacy aggregates and exact canonical grant sets; consumers authorize those grants.
    /// </summary>
    /// <param name="signingKey">The per-run signing key.</param>
    /// <param name="request">The identity.</param>
    /// <param name="now">The issue time.</param>
    /// <returns>The compact JWT.</returns>
    /// <exception cref="ArgumentException">The explicit authenticated surface is outside the closed owner vocabulary.</exception>
    /// <exception cref="ArgumentException">The request contains an unsupported authenticated surface.</exception>
    public static string Create(string signingKey, CompositionTokenRequest request, DateTimeOffset now)
    {
        ArgumentException.ThrowIfNullOrWhiteSpace(signingKey);
        ArgumentNullException.ThrowIfNull(request);
        ArgumentException.ThrowIfNullOrWhiteSpace(request.Subject);
        if (request.Surface is not (null or "ui" or "agent" or "service"))
        {
            throw new ArgumentException("The authenticated surface must use the closed owner vocabulary.", nameof(request));
        }

        if (request.TokenId is not null && string.IsNullOrWhiteSpace(request.TokenId))
        {
            throw new ArgumentException("The token identifier must not be empty or whitespace when specified.", nameof(request));
        }

        Dictionary<string, object> claims = new(StringComparer.Ordinal)
        {
            ["iss"] = CompositionEnvironment.TokenIssuer,
            ["aud"] = request.MemoriesApi ? "memories-api" : CompositionEnvironment.TokenAudience,
            ["sub"] = request.Subject,
            ["iat"] = now.ToUnixTimeSeconds(),
            ["nbf"] = now.AddMinutes(-1).ToUnixTimeSeconds(),
            ["exp"] = now.Add(request.Lifetime).ToUnixTimeSeconds(),
        };
        if (request.Tenants.Count > 0)
        {
            string[] tenants = [.. request.Tenants];
            claims["tenants"] = string.Join(' ', tenants);
            claims["eventstore:tenant"] = tenants;
        }

        if (request.Domains.Count > 0)
        {
            string[] domains = [.. request.Domains];
            claims["domains"] = string.Join(' ', domains);
            claims["eventstore:domain"] = domains;
        }

        if (request.Permissions.Count > 0)
        {
            string[] permissions = [.. request.Permissions];
            claims["permissions"] = string.Join(' ', permissions);
            claims["eventstore:permission"] = permissions;
        }

        if (request.GlobalAdministrator)
        {
            claims["role"] = "GlobalAdministrator";
            claims["global_admin"] = true;
        }

        if (request.Surface is not null)
        {
            claims["eventstore:surface"] = request.Surface;
        }

        if (request.TokenId is not null)
        {
            claims["jti"] = request.TokenId;
        }

        string header = Encode(JsonSerializer.SerializeToUtf8Bytes(new Dictionary<string, string>(StringComparer.Ordinal) { ["alg"] = "HS256", ["typ"] = "JWT" }));
        string payload = Encode(JsonSerializer.SerializeToUtf8Bytes(claims));
        string signed = header + "." + payload;
        byte[] signature = HMACSHA256.HashData(Encoding.UTF8.GetBytes(signingKey), Encoding.ASCII.GetBytes(signed));
        return signed + "." + Encode(signature);
    }

    private static string Encode(byte[] value) =>
        Convert.ToBase64String(value).TrimEnd('=').Replace('+', '-').Replace('/', '_');
}
