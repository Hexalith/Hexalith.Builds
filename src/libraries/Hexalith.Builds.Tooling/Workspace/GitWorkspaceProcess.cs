// <copyright file="GitWorkspaceProcess.cs" company="ITANEO">
// Copyright (c) ITANEO (https://www.itaneo.com). All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>

namespace Hexalith.Builds.Tooling.Workspace;

using Hexalith.Builds.Tooling.Runtime;

/// <summary>Runs bounded Git inspections and recorded-gitlink submodule operations.</summary>
internal static class GitWorkspaceProcess
{
    /// <summary>Gets the bound for checking out a required direct submodule.</summary>
    internal static TimeSpan SubmoduleUpdateTimeout { get; } = TimeSpan.FromMinutes(10);

    /// <summary>Runs a bounded Git inspection for callers with synchronous contracts.</summary>
    /// <param name="directory">The Git working directory.</param>
    /// <param name="maximumOutputCharacters">The maximum captured standard-output characters.</param>
    /// <param name="standardInput">Optional exact bytes sent to Git.</param>
    /// <param name="cancellationToken">The owning cancellation token, when provided.</param>
    /// <param name="arguments">The Git inspection arguments.</param>
    /// <returns>The bounded process result.</returns>
#pragma warning disable VSTHRD002 // Synchronous contract; bounded Git inspection never captures this context.
    internal static CompositionProcessResult Run(string directory, int maximumOutputCharacters, ReadOnlyMemory<byte> standardInput, CancellationToken cancellationToken, params string[] arguments)
        => RunAsync(directory, maximumOutputCharacters, standardInput, arguments, cancellationToken).GetAwaiter().GetResult();
#pragma warning restore VSTHRD002

    /// <summary>Runs Git without inherited recursive-submodule configuration.</summary>
    /// <param name="directory">The Git working directory.</param>
    /// <param name="cancellationToken">The cancellation token.</param>
    /// <param name="arguments">The Git arguments.</param>
    /// <returns>The bounded process result.</returns>
    internal static Task<CompositionProcessResult> RunAsync(string directory, CancellationToken cancellationToken, params string[] arguments)
        => RunAsync(directory, 65_536, cancellationToken, arguments);

    /// <summary>Runs Git with an explicit output bound for large read-only inventories.</summary>
    /// <param name="directory">The Git working directory.</param>
    /// <param name="maximumOutputCharacters">The maximum captured standard-output characters.</param>
    /// <param name="cancellationToken">The cancellation token.</param>
    /// <param name="arguments">The Git arguments.</param>
    /// <returns>The bounded process result.</returns>
    internal static Task<CompositionProcessResult> RunAsync(string directory, int maximumOutputCharacters, CancellationToken cancellationToken, params string[] arguments)
        => RunAsync(directory, maximumOutputCharacters, default, arguments, cancellationToken);

    private static Task<CompositionProcessResult> RunAsync(string directory, int maximumOutputCharacters, ReadOnlyMemory<byte> standardInput, string[] arguments, CancellationToken cancellationToken)
    {
        string[] command = ["-c", "submodule.recurse=false", "-C", directory, .. arguments];
        Dictionary<string, string> environment = [with(StringComparer.Ordinal)];
        string[] transportVariables =
        [
            "GIT_ALLOW_PROTOCOL",
            "GIT_CONFIG_COUNT",
            "GIT_CONFIG_GLOBAL",
            "GIT_CONFIG_NOSYSTEM",
            "GIT_CONFIG_PARAMETERS",
            "GIT_CONFIG_SYSTEM",
            "GIT_SSH",
            "GIT_SSH_COMMAND",
            "GIT_SSH_VARIANT",
            "GIT_ASKPASS",
            "GIT_TERMINAL_PROMPT",
            "XDG_CONFIG_HOME",
            "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
            "http_proxy", "https_proxy", "all_proxy", "no_proxy",
            "GIT_HTTP_PROXY_AUTHMETHOD", "GIT_PROXY_COMMAND",
            "GIT_SSL_CAINFO", "GIT_SSL_CAPATH", "GIT_SSL_NO_VERIFY", "GIT_SSL_CERT", "GIT_SSL_KEY",
            "SSH_AUTH_SOCK",
            "SSH_ASKPASS",
            "SSH_ASKPASS_REQUIRE",
        ];
        foreach (string variable in transportVariables)
        {
            string? value = Environment.GetEnvironmentVariable(variable);
            if (!string.IsNullOrEmpty(value))
            {
                environment[variable] = value;
            }
        }

        foreach (System.Collections.DictionaryEntry variable in Environment.GetEnvironmentVariables())
        {
            string name = (string)variable.Key;
            if ((name.StartsWith("GIT_CONFIG_KEY_", StringComparison.Ordinal)
                || name.StartsWith("GIT_CONFIG_VALUE_", StringComparison.Ordinal))
                && variable.Value is string value)
            {
                environment[name] = value;
            }
        }

        TimeSpan timeout = arguments.Length >= 2 && arguments[0] == "submodule" && arguments[1] == "update"
            ? SubmoduleUpdateTimeout
            : TimeSpan.FromMinutes(2);
        return CompositionProcess.RunAsync(
            CompositionProcess.CreateStartInfo("git", command, directory, environment),
            timeout,
            maximumOutputCharacters,
            cancellationToken,
            standardInput);
    }
}
