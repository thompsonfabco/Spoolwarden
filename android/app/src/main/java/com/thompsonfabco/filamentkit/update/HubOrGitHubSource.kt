package com.thompsonfabco.filamentkit.update

import com.thompsonfabco.filamentkit.net.ApiError
import com.thompsonfabco.filamentkit.net.ServerInfo
import java.io.File

/**
 * S-16 "Use GitHub when the Hub can't answer": [withGitHub] (the Hub first, then GitHub Releases) while [useGitHub]
 * says so, else the paired Hub alone ([hub]; none paired is `ApiError.noHubPaired`). [useGitHub] is read at every
 * check and every download, so the switch applies without a restart and, while it is off, GitHub is never asked.
 */
class HubOrGitHubSource(
    private val hub: () -> UpdateSource?,
    private val withGitHub: UpdateSource,
    private val useGitHub: suspend () -> Boolean,
) : UpdateSource {
    @Volatile private var last: UpdateSource? = null

    override val isGitHub: Boolean get() = last?.isGitHub ?: false

    override suspend fun info(): ServerInfo {
        val source = if (useGitHub()) withGitHub else hubOnly()
        return source.info().also { last = source }
    }

    override suspend fun downloadApk(to: File, onProgress: (Long, Long) -> Unit) {
        if (useGitHub()) withGitHub.downloadApk(to, onProgress) else hubOnly().downloadApk(to, onProgress)
    }

    private fun hubOnly(): UpdateSource = hub() ?: throw ApiError.noHubPaired()
}
