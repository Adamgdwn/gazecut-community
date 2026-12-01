GazeCut for Apple Silicon Mac: Developer ID beta

Requires macOS 15.5 or newer. Intel Macs are not supported by this package.
The build verifies Apple Developer ID signatures, hardened runtime and secure
timestamps. Distribute only after Apple notarization, stapled-ticket validation
and exact release approval. Fresh-Mac acceptance is a separate check.

Do not bypass Gatekeeper or remove quarantine.
After notarization, verify the stapled tickets and Gatekeeper assessment,
then open the disk image and drag GazeCut.app to Applications on a test Mac.
Keep a copy of the prior app for rollback. Preserve recordings and settings.

Allow camera and microphone access only when you want to record. Screen
Recording permission is needed only for a screen recording workflow.
Run Test my setup and make a short test video with the exact signed package.
Every camera, hub and Mac model is not yet qualified. Hour-long physical
recording endurance has not been established.

Removal: quit GazeCut and move only GazeCut.app to Trash. Keep your recordings.
Upgrade/rollback: quit, retain the prior app, replace it with the new app;
restore the retained app to roll back. Do not delete your user data.

Help, bugs and feature suggestions: support@gazecut.com
Do not send recordings, licence files, private keys or passwords.
Bundled library notices: Contents/Resources/licenses/native.
Third-party source and build information: delivery.gazecut.com/source/macos
Qt libraries and FFmpeg tools are separate replaceable files in the app bundle.
The LGPL permits modification, replacement and reverse engineering needed
to debug changes to its covered libraries. Purchase terms retain those rights.
