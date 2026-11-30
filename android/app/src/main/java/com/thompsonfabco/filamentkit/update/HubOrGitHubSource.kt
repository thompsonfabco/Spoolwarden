package com.thompsonfabco.filamentkit.update

import com.thompsonfabco.filamentkit.net.ApiError
import com.thompsonfabco.filamentkit.net.ServerInfo
import java.io.File

/**
 * S-16 "Use GitHub when the Hub can't answer": [withGitHub] (the Hub first, then GitHub Releases) while [useGitHub]
 * says so, else the paired Hub alone ([hub]; none paired is `ApiError.noHubPaired`). [useGitHub] is read at every
 * check and every download, so the switch applies without a restart and, while it is off, GitHub is never asked.
 * The download comes from whoever made the last offer: the Hub's offer from the Hub, GitHub's from GitHub; GitHub's
 * offer after the switch went off is refused (`not_found`) rather than fetched from the Hub, which did not make it.
 */
class HubOrGitHubSource(
    private val hub: () -> UpdateSource?,
    private val withGitHub: UpdateSource,
    private val useGitHub: suspend () -> Boolean,
) : UpdateSource {
    @Volatile private var lastFromGitHub = false

    override val isGitHub: Boolean get() = lastFromGitHub

    override suspend fun info(): ServerInfo {
        val source = if (useGitHub()) withGitHub else hubOnly()
        return source.info().also { lastFromGitHub = source.isGitHub }
    }

    override suspend fun downloadApk(to: File, onProgress: (Long, Long) -> Unit) {
        val source = when {
            !lastFromGitHub -> hubOnly()
            useGitHub() -> withGitHub      // its last answer was GitHub's, so it downloads from GitHub
            else -> throw ApiError(0, "not_found", "The offer came from GitHub, and GitHub is switched off.")
        }
        source.downloadApk(to, onProgress)
    }

    private fun hubOnly(): UpdateSource = hub() ?: throw ApiError.noHubPaired()
}
