package com.thompsonfabco.spoolwarden.data

import android.content.Context
import androidx.datastore.core.DataStore
import androidx.datastore.preferences.core.Preferences
import androidx.datastore.preferences.core.booleanPreferencesKey
import androidx.datastore.preferences.core.edit
import androidx.datastore.preferences.core.emptyPreferences
import androidx.datastore.preferences.preferencesDataStore
import java.io.IOException
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.catch
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.flow.map

/**
 * The security rows that belong to this phone alone (the Hub stores nothing about them): whether the app looks for
 * updates by itself (S-15) and whether it may ask GitHub when the Hub cannot answer (S-16). Its own DataStore, so the
 * pairing's store is never touched. An unreadable store reads as the defaults.
 */
class AppSecurityPrefs(private val store: DataStore<Preferences>) {
    private val prefs: Flow<Preferences> = store.data.catch { if (it is IOException) emit(emptyPreferences()) else throw it }

    /** S-15 "Look for app updates by itself": off, the app checks only when the person taps Check for updates. */
    val updateCheck: Flow<Boolean> = prefs.map { it[UPDATE_CHECK] ?: DEFAULT_UPDATE_CHECK }

    /** S-16 "Use GitHub when the Hub can't answer": off, updates come from the Hub alone and GitHub is never asked. */
    val updateGitHub: Flow<Boolean> = prefs.map { it[UPDATE_GITHUB] ?: DEFAULT_UPDATE_GITHUB }

    /** Read at each check, so a change applies without a restart. */
    suspend fun checksByItself(): Boolean = try {
        updateCheck.first()
    } catch (_: IOException) {
        DEFAULT_UPDATE_CHECK
    }

    /** Read at each check and each download, so a change applies without a restart. */
    suspend fun usesGitHub(): Boolean = try {
        updateGitHub.first()
    } catch (_: IOException) {
        DEFAULT_UPDATE_GITHUB
    }

    suspend fun setUpdateCheck(on: Boolean) {
        store.edit { it[UPDATE_CHECK] = on }
    }

    suspend fun setUpdateGitHub(on: Boolean) {
        store.edit { it[UPDATE_GITHUB] = on }
    }

    companion object {
        /** The defaults of both switches, in this one place (owner's answer Q5: both on). */
        const val DEFAULT_UPDATE_CHECK = true
        const val DEFAULT_UPDATE_GITHUB = true

        private val UPDATE_CHECK = booleanPreferencesKey("update_check")
        private val UPDATE_GITHUB = booleanPreferencesKey("update_github")

        private val Context.dataStore by preferencesDataStore("app_security")

        fun create(context: Context): AppSecurityPrefs = AppSecurityPrefs(context.applicationContext.dataStore)
    }
}
