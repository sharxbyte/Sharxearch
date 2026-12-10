import java.util.Properties

plugins {
    id("com.android.application")
}

// Release signing key lives outside the repo (created by make-release-key.ps1).
val signingFile = file(System.getenv("WAKEREMOTE_SIGNING")
    ?: "${System.getenv("LOCALAPPDATA")}/Sharxearch/android/signing.properties")
val signing = Properties().apply { if (signingFile.exists()) signingFile.inputStream().use { load(it) } }

android {
    namespace = "com.sharxbyte.wakeremote"
    compileSdk = 36

    defaultConfig {
        applicationId = "com.sharxbyte.wakeremote"
        minSdk = 29
        targetSdk = 36
        versionCode = 2
        versionName = "1.1"
    }
    signingConfigs {
        if (!signing.isEmpty) {
            create("release") {
                storeFile = file(signing.getProperty("storeFile"))
                storePassword = signing.getProperty("storePassword")
                keyAlias = signing.getProperty("keyAlias")
                keyPassword = signing.getProperty("keyPassword")
            }
        }
    }
    buildTypes {
        release {
            isMinifyEnabled = false
            if (!signing.isEmpty) signingConfig = signingConfigs.getByName("release")
        }
    }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
}

dependencies {
    implementation("com.journeyapps:zxing-android-embedded:4.3.0")
    implementation("androidx.core:core:1.13.1")      // needed at runtime by the scanner's permission check
    testImplementation("junit:junit:4.13.2")
}