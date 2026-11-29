plugins {
    id("com.android.application")
}

android {
    namespace = "com.backyardbotics.spielberg"
    compileSdk = 37

    defaultConfig {
        applicationId = "com.backyardbotics.spielberg"
        minSdk = 28 // Realme 2 is Android 9, Galaxy J6 Android 10
        targetSdk = 36
        versionCode = 1
        versionName = "0.1.0"
    }
    buildTypes {
        release { isMinifyEnabled = false }
    }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
}

dependencies {
    implementation("androidx.activity:activity-ktx:1.13.0")
    implementation("androidx.lifecycle:lifecycle-runtime-ktx:2.11.1")
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-android:1.11.0")
    implementation("com.squareup.okhttp3:okhttp:5.5.1")
}
