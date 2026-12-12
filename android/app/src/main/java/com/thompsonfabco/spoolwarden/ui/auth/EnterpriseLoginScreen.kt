package com.thompsonfabco.spoolwarden.ui.auth

import android.content.ActivityNotFoundException
import android.content.Intent
import android.net.Uri
import android.os.Bundle
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.text.KeyboardActions
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.Button
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.unit.dp
import com.thompsonfabco.spoolwarden.R
import com.thompsonfabco.spoolwarden.ui.theme.SpoolwardenTheme

/**
 * Sign-in screen for Enterprise Hubs: supports direct username/password and generic Chrome Custom Tab PKCE browser hand-off,
 * then the second-factor code and the required password change when the Hub asks for them ([SignInStep]).
 */
@Composable
fun EnterpriseLoginScreen(
    viewModel: EnterpriseLoginViewModel,
    hubBaseUrl: String,
    sessionExpiredNotice: Boolean = false,
    onSignedIn: () -> Unit,
    modifier: Modifier = Modifier,
) {
    val state by viewModel.state.collectAsState()
    val context = LocalContext.current
    var username by remember { mutableStateOf("") }
    var password by remember { mutableStateOf("") }

    LaunchedEffect(Unit) {
        viewModel.loadCapabilities()
    }

    val methods = state.capabilities.methods
    val showPasswordForm = methods.isEmpty() || "local" in methods || "ldap" in methods
    val launchBrowserSignIn = {
        val url = viewModel.buildBrowserAuthUrl(hubBaseUrl)
        val intent = Intent(Intent.ACTION_VIEW, Uri.parse(url)).apply {
            putExtras(
                Bundle().apply {
                    putBinder("android.support.customtabs.extra.SESSION", null)
                },
            )
        }
        try {
            context.startActivity(intent)
        } catch (_: ActivityNotFoundException) {
            viewModel.reportError(context.getString(R.string.ent_signin_failed))
        }
    }

    val space = SpoolwardenTheme.space
    Scaffold(modifier = modifier.fillMaxSize()) { innerPadding ->
        Column(
            modifier = Modifier
                .padding(innerPadding)
                .padding(space.s5)
                .fillMaxSize(),
            verticalArrangement = Arrangement.Center,
        ) {
            Text(
                text = stringResource(R.string.ent_signin_product_title),
                style = MaterialTheme.typography.headlineSmall,
            )
            if (sessionExpiredNotice) {
                Spacer(Modifier.height(space.s2))
                Text(
                    text = stringResource(R.string.ent_signin_session_expired),
                    style = MaterialTheme.typography.bodyMedium,
                    color = MaterialTheme.colorScheme.error,
                )
            }
            if (state.error != null) {
                Spacer(Modifier.height(space.s2))
                Text(
                    text = state.error.orEmpty(),
                    style = MaterialTheme.typography.bodyMedium,
                    color = MaterialTheme.colorScheme.error,
                )
            }
            if (state.step == SignInStep.Code) {
                CodeStep(viewModel, state.busy, onSignedIn)
            } else if (state.step == SignInStep.ChangePassword) {
                ChangePasswordStep(viewModel, state.busy, onSignedIn)
            } else if (showPasswordForm) {
                Spacer(Modifier.height(space.s4))
                OutlinedTextField(
                    value = username,
                    onValueChange = { username = it },
                    label = { Text(stringResource(R.string.ent_signin_username)) },
                    singleLine = true,
                    enabled = !state.busy,
                    keyboardOptions = KeyboardOptions(imeAction = ImeAction.Next),
                    modifier = Modifier.fillMaxWidth(),
                )
                Spacer(Modifier.height(space.s3))
                OutlinedTextField(
                    value = password,
                    onValueChange = { password = it },
                    label = { Text(stringResource(R.string.ent_signin_password)) },
                    singleLine = true,
                    enabled = !state.busy,
                    visualTransformation = PasswordVisualTransformation(),
                    keyboardOptions = KeyboardOptions(
                        keyboardType = KeyboardType.Password,
                        imeAction = ImeAction.Done,
                    ),
                    keyboardActions = KeyboardActions(
                        onDone = { viewModel.loginWithPassword(username, password, onSignedIn) },
                    ),
                    modifier = Modifier.fillMaxWidth(),
                )
                Spacer(Modifier.height(space.s4))
                Button(
                    onClick = { viewModel.loginWithPassword(username, password, onSignedIn) },
                    enabled = !state.busy,
                    modifier = Modifier.fillMaxWidth(),
                ) {
                    if (state.busy) {
                        CircularProgressIndicator(strokeWidth = 2.dp)
                    } else {
                        Text(stringResource(R.string.ent_signin_submit))
                    }
                }
                Spacer(Modifier.height(space.s3))
                OutlinedButton(
                    onClick = launchBrowserSignIn,
                    enabled = !state.busy,
                    modifier = Modifier.fillMaxWidth(),
                ) {
                    Text(stringResource(R.string.ent_auth_browser_signin_btn))
                }
            } else {
                Spacer(Modifier.height(space.s4))
                Button(
                    onClick = launchBrowserSignIn,
                    enabled = !state.busy,
                    modifier = Modifier.fillMaxWidth(),
                ) {
                    if (state.busy) {
                        CircularProgressIndicator(strokeWidth = 2.dp)
                    } else {
                        Text(stringResource(R.string.ent_auth_browser_signin_btn))
                    }
                }
            }
        }
    }
}

/** The second-factor step: one code field (authenticator or recovery code) sent to the Hub's MFA check. */
@Composable
private fun CodeStep(viewModel: EnterpriseLoginViewModel, busy: Boolean, onSignedIn: () -> Unit) {
    var code by remember { mutableStateOf("") }
    val space = SpoolwardenTheme.space
    Spacer(Modifier.height(space.s4))
    Text(text = stringResource(R.string.ent_signin_code_prompt), style = MaterialTheme.typography.bodyMedium)
    Spacer(Modifier.height(space.s3))
    OutlinedTextField(
        value = code,
        onValueChange = { code = it },
        label = { Text(stringResource(R.string.ent_signin_code_label)) },
        singleLine = true,
        enabled = !busy,
        keyboardOptions = KeyboardOptions(imeAction = ImeAction.Done),
        keyboardActions = KeyboardActions(onDone = { viewModel.verifyCode(code, onSignedIn) }),
        modifier = Modifier.fillMaxWidth(),
    )
    Spacer(Modifier.height(space.s4))
    Button(onClick = { viewModel.verifyCode(code, onSignedIn) }, enabled = !busy, modifier = Modifier.fillMaxWidth()) {
        if (busy) CircularProgressIndicator(strokeWidth = 2.dp) else Text(stringResource(R.string.ent_signin_code_submit))
    }
    Spacer(Modifier.height(space.s3))
    TextButton(onClick = viewModel::cancelStep, enabled = !busy, modifier = Modifier.fillMaxWidth()) {
        Text(stringResource(R.string.common_cancel))
    }
}

/** The required password change: current, new and repeated new password, sent with the restricted session. */
@Composable
private fun ChangePasswordStep(viewModel: EnterpriseLoginViewModel, busy: Boolean, onSignedIn: () -> Unit) {
    var current by remember { mutableStateOf("") }
    var new by remember { mutableStateOf("") }
    var confirm by remember { mutableStateOf("") }
    val space = SpoolwardenTheme.space
    val submit = { viewModel.changePassword(current, new, confirm, onSignedIn) }
    Spacer(Modifier.height(space.s4))
    PasswordField(current, { current = it }, stringResource(R.string.ent_pw_current), busy, ImeAction.Next) {}
    Spacer(Modifier.height(space.s3))
    PasswordField(new, { new = it }, stringResource(R.string.ent_pw_new), busy, ImeAction.Next) {}
    Spacer(Modifier.height(space.s3))
    PasswordField(confirm, { confirm = it }, stringResource(R.string.ent_pw_confirm), busy, ImeAction.Done, submit)
    Spacer(Modifier.height(space.s4))
    Button(onClick = submit, enabled = !busy, modifier = Modifier.fillMaxWidth()) {
        if (busy) CircularProgressIndicator(strokeWidth = 2.dp) else Text(stringResource(R.string.ent_pw_change_btn))
    }
    Spacer(Modifier.height(space.s3))
    TextButton(onClick = viewModel::cancelStep, enabled = !busy, modifier = Modifier.fillMaxWidth()) {
        Text(stringResource(R.string.common_cancel))
    }
}

@Composable
private fun PasswordField(
    value: String,
    onChange: (String) -> Unit,
    label: String,
    busy: Boolean,
    imeAction: ImeAction,
    onDone: () -> Unit,
) {
    OutlinedTextField(
        value = value,
        onValueChange = onChange,
        label = { Text(label) },
        singleLine = true,
        enabled = !busy,
        visualTransformation = PasswordVisualTransformation(),
        keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Password, imeAction = imeAction),
        keyboardActions = KeyboardActions(onDone = { onDone() }),
        modifier = Modifier.fillMaxWidth(),
    )
}
