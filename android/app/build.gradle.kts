import java.time.Duration

plugins {
    alias(libs.plugins.android.application)
    alias(libs.plugins.kotlin.compose)
    alias(libs.plugins.kotlin.serialization)
}

// The app carries the kit's version, so nothing here is bumped by hand. The code is the release workflow's formula.
val kitVersion: MatchResult = Regex("""(?m)^__version__ = "(\d+)\.(\d+)\.(\d+)"\s*$""")
    .find(rootDir.resolve("../server/spoolwarden/__init__.py").readText())
    ?: error("server/spoolwarden/__init__.py has no MAJOR.MINOR.PATCH __version__")
val kitVersionCode = kitVersion.groupValues.let { (_, major, minor, patch) ->
    major.toInt() * 10000 + minor.toInt() * 100 + patch.toInt()
}


android {
    namespace = "com.thompsonfabco.spoolwarden"
    compileSdk = 37

    defaultConfig {
        applicationId = "com.thompsonfabco.filamentkit"
        minSdk = 29
        targetSdk = 37
        // The update check compares this with the server's app/version.txt; tools/make_release.sh passes the same
        // SPOOLWARDEN_VERSION_CODE (or the old FK_VERSION_CODE) to this build and writes it to version.txt.
        // the new name first, then the old one (tools/make_release.sh still sets FK_VERSION_CODE)
        versionCode = (System.getenv("SPOOLWARDEN_VERSION_CODE")?.takeIf { it.isNotBlank() } ?: System.getenv("FK_VERSION_CODE"))?.takeIf { it.isNotBlank() }?.let {
            it.trim().toIntOrNull()?.takeIf { v -> v > 0 } ?: error("SPOOLWARDEN_VERSION_CODE must be a whole number above 0, got '$it'")
        } ?: kitVersionCode
        versionName = kitVersion.groupValues.drop(1).joinToString(".")
        testInstrumentationRunner = "androidx.test.runner.AndroidJUnitRunner"
    }

    signingConfigs {
        // Release signing comes from the environment only (tools/make_release.sh sets it up).
        val ksPath = System.getenv("SPOOLWARDEN_KEYSTORE")?.takeIf { it.isNotBlank() } ?: System.getenv("FK_KEYSTORE")
        val ksPassword = System.getenv("SPOOLWARDEN_KEYSTORE_PASSWORD")?.takeIf { it.isNotBlank() } ?: System.getenv("FK_KEYSTORE_PASSWORD")
        if (!ksPath.isNullOrBlank() && !ksPassword.isNullOrBlank()) {
            create("release") {
                storeFile = file(ksPath)
                storePassword = ksPassword
                keyAlias = "filament-kit"
                keyPassword = ksPassword
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = true
            proguardFiles(getDefaultProguardFile("proguard-android-optimize.txt"), "proguard-rules.pro")
            ndk {
                abiFilters += listOf("arm64-v8a", "armeabi-v7a")
            }
            signingConfigs.findByName("release")?.let { signingConfig = it }
        }
    }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_21
        targetCompatibility = JavaVersion.VERSION_21
    }
    buildFeatures {
        compose = true
        buildConfig = true
    }
    testOptions {
        unitTests.isIncludeAndroidResources = true
        unitTests.all {
            // Robolectric native graphics (Bitmap codecs) needs JDK internals on JDK 17+.
            it.jvmArgs("--add-exports=java.base/jdk.internal.access=ALL-UNNAMED")
            it.timeout.set(Duration.ofMinutes(20))
            // half the cores, at least 1 and at most the run's Gradle worker count (--max-workers, org.gradle.workers.max)
            it.maxParallelForks = (Runtime.getRuntime().availableProcessors() / 2)
                .coerceIn(1, gradle.startParameter.maxWorkerCount.coerceAtLeast(1))
        }
    }
}

// THIRD-PARTY.md and LICENSE live at the repository root; the APK gets copies as assets for the Licences screen.
abstract class CopyNotices : DefaultTask() {
    @get:InputFiles abstract val notices: ConfigurableFileCollection
    @get:OutputDirectory abstract val outputDir: DirectoryProperty
    @TaskAction fun copy() {
        val out = outputDir.get().asFile
        out.deleteRecursively()
        out.mkdirs()
        notices.files.forEach { it.copyTo(out.resolve(it.name)) }
    }
}

val copyNotices = tasks.register<CopyNotices>("copyNotices") {
    notices.from(rootProject.file("../THIRD-PARTY.md"), rootProject.file("../LICENSE"))
}

androidComponents {
    onVariants { variant ->
        variant.sources.assets?.addGeneratedSourceDirectory(copyNotices, CopyNotices::outputDir)
    }
}

dependencies {
    implementation(platform(libs.androidx.compose.bom))
    implementation(libs.androidx.core.ktx)
    implementation(libs.androidx.core.splashscreen)
    implementation(libs.androidx.exifinterface)
    implementation(libs.androidx.activity.compose)
    implementation(libs.androidx.compose.ui)
    implementation(libs.androidx.compose.material3)
    implementation(libs.androidx.compose.material3.adaptive)
    implementation(libs.androidx.compose.material3.adaptive.navigation.suite)
    implementation(libs.androidx.compose.ui.tooling.preview)
    implementation(libs.kotlinx.serialization.json)
    implementation(libs.okhttp)
    implementation(libs.kotlinx.coroutines.android)
    implementation(libs.androidx.lifecycle.viewmodel.compose)
    implementation(libs.androidx.lifecycle.viewmodel)
    implementation(libs.androidx.lifecycle.runtime.compose)
    implementation(libs.androidx.datastore.preferences)
    implementation(libs.androidx.camera.core)
    implementation(libs.androidx.camera.camera2)
    implementation(libs.androidx.camera.lifecycle)
    implementation(libs.androidx.camera.view)
    implementation(libs.androidx.navigation.compose)
    implementation(libs.zxing.cpp)
    implementation(libs.androidx.media3.exoplayer)
    implementation(libs.androidx.media3.exoplayer.hls)
    implementation(libs.androidx.media3.datasource.okhttp)
    implementation(libs.androidx.media3.ui)

    testImplementation(libs.junit)
    testImplementation(libs.kotlinx.coroutines.test)
    testImplementation(libs.robolectric)
    testImplementation(platform(libs.androidx.compose.bom))
    testImplementation(libs.androidx.compose.ui.test.junit4)
    testImplementation(libs.okhttp.tls)
    testImplementation(libs.okhttp.mockwebserver3)

    androidTestImplementation(platform(libs.androidx.compose.bom))
    androidTestImplementation(libs.androidx.compose.ui.test.junit4)
    androidTestImplementation(libs.androidx.test.ext.junit)
    androidTestImplementation(libs.androidx.test.runner)
    androidTestImplementation(libs.androidx.test.rules)
    // Compose ui-test pulls an Espresso too old for API 37 (InputManager.getInstance is gone); pin a current one.
    androidTestImplementation(libs.androidx.test.espresso.core)
    androidTestImplementation(libs.okhttp.tls)
    androidTestImplementation(libs.okhttp.mockwebserver3)
    // Only for QrDecoderComparisonTest: ML Kit is the scanner zxing-cpp replaced, ZXing core draws the test QR
    // codes. Neither is in the APK.
    androidTestImplementation(libs.mlkit.barcode.scanning)
    androidTestImplementation(libs.zxing.core)
    debugImplementation(libs.androidx.compose.ui.test.manifest)
}
