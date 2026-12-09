package com.thompsonfabco.spoolwarden.ui.search

/**
 * [url] when it is a web address (http or https), else null: the Hub's page address is opened in the browser only
 * then. The app never builds the address itself.
 */
internal fun webLink(url: String?): String? {
    val link = url?.trim()?.takeIf { it.isNotEmpty() } ?: return null
    return link.takeIf { it.startsWith("http://", ignoreCase = true) || it.startsWith("https://", ignoreCase = true) }
}
