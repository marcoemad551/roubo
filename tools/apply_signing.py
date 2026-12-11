#!/usr/bin/env python3
"""Point the generated Android app module at the ROUBO release keystore.

`flutter create` regenerates android/ on every CI run and the stock template
signs release builds with the throwaway debug key. This rewrites the app
module's build file so the release build reads android/key.properties and signs
with the release keystore that the workflow decoded from repository secrets.

Usage: python3 tools/apply_signing.py android/app
"""
import pathlib
import sys

KTS_IMPORTS = """import java.io.FileInputStream
import java.util.Properties

"""

KTS_LOADER = """
val keystoreProperties = Properties()
val keystorePropertiesFile = rootProject.file("key.properties")
if (keystorePropertiesFile.exists()) {
    keystoreProperties.load(FileInputStream(keystorePropertiesFile))
}

"""

KTS_SIGNING = """    signingConfigs {
        create("release") {
            storeFile = file(keystoreProperties["storeFile"] as String)
            storePassword = keystoreProperties["storePassword"] as String
            keyAlias = keystoreProperties["keyAlias"] as String
            keyPassword = keystoreProperties["keyPassword"] as String
        }
    }

"""

GROOVY_LOADER = """
def keystoreProperties = new Properties()
def keystorePropertiesFile = rootProject.file('key.properties')
if (keystorePropertiesFile.exists()) {
    keystorePropertiesFile.withInputStream { keystoreProperties.load(it) }
}

"""

GROOVY_SIGNING = """    signingConfigs {
        release {
            storeFile file(keystoreProperties['storeFile'])
            storePassword keystoreProperties['storePassword']
            keyAlias keystoreProperties['keyAlias']
            keyPassword keystoreProperties['keyPassword']
        }
    }

"""


def fail(message):
    sys.exit("apply_signing: " + message)


def main():
    app = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else "android/app")
    kts = app / "build.gradle.kts"
    groovy = app / "build.gradle"
    if kts.exists():
        path, kind = kts, "kts"
    elif groovy.exists():
        path, kind = groovy, "groovy"
    else:
        fail("no build.gradle or build.gradle.kts in %s" % app)

    src = path.read_text()
    if "keystoreProperties" in src:
        fail("%s already patched" % path)

    anchor = "\nandroid {"
    if anchor not in src:
        anchor = "android {"
    if anchor not in src:
        fail("could not find the android block in %s" % path)

    if kind == "kts":
        # `java.util.Properties` does not resolve inside a Gradle Kotlin script
        # (`java` is the Java plugin extension there), so the imports have to be
        # at the very top of the file.
        if not src.startswith("import java.util.Properties"):
            src = KTS_IMPORTS + src
        loader, signing = KTS_LOADER, KTS_SIGNING
        debug_refs = ('signingConfig = signingConfigs.getByName("debug")',
                      'signingConfigs.getByName("debug")')
        release_ref = 'signingConfig = signingConfigs.getByName("release")'
    else:
        loader, signing = GROOVY_LOADER, GROOVY_SIGNING
        debug_refs = ("signingConfig signingConfigs.debug",)
        release_ref = "signingConfig signingConfigs.release"

    src = src.replace(anchor, loader + anchor.lstrip("\n"), 1)

    build_types = "\n    buildTypes {"
    if build_types not in src:
        fail("could not find the buildTypes block in %s" % path)
    src = src.replace(build_types, "\n" + signing + "    buildTypes {", 1)

    replaced = False
    for ref in debug_refs:
        if ref in src:
            src = src.replace(ref, release_ref)
            replaced = True
            break
    if not replaced:
        fail("could not find the release signing line in %s" % path)

    if any(ref in src for ref in debug_refs):
        fail("debug signing reference still present in %s" % path)
    if release_ref not in src:
        fail("release signing reference missing in %s" % path)

    path.write_text(src)
    print("apply_signing: %s now signs release builds with the ROUBO key" % path)


if __name__ == "__main__":
    main()
