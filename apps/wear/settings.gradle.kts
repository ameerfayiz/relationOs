pluginManagement {
    repositories {
        google()
        mavenCentral()
        gradlePluginPortal()
    }
}

dependencyResolutionManagement {
    repositoriesMode.set(RepositoriesMode.FAIL_ON_PROJECT_REPOS)
    repositories {
        google()
        mavenCentral()
    }
}

rootProject.name = "relationos-wear"

// The watch ↔ phone contract (pure JVM: tested anywhere, no device).
include(":protocol")
// The Wear OS app.
include(":app")
