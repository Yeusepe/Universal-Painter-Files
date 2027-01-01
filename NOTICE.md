# Notices

## Bundled open-source dependency

The plugin includes unchanged version-handling modules from PyPA's
[packaging 23.2](https://pypi.org/project/packaging/23.2/), distributed under
BSD-2-Clause or Apache-2.0. Its attribution and both license texts are retained
in [the bundled library](universal_spp_plugin/lib/_vendor/packaging/LICENSE).
These licensed library files are separate from the independently written
Painter interoperability code described below.

The built converter also contains
[imagecodecs](https://pypi.org/project/imagecodecs/) (BSD-3-Clause) with the OpenJPEG,
libjxl, Highway, Brotli and Little CMS libraries, which read and write JPEG 2000 and
JPEG XL images. The license texts are in the converter's `_internal/imagecodecs/licenses`
and `_internal/imagecodecs-*.dist-info` folders.

## Unofficial project

Universal SPP is an unofficial interoperability project. It is not affiliated
with, endorsed by, sponsored by, or authorized by Adobe.

Adobe and Substance 3D Painter are either registered trademarks or trademarks of
Adobe in the United States and/or other countries. All other trademarks are the
property of their respective owners.

Adobe trademarks are used here only to identify the Adobe product that this
project works with. Universal SPP does not use Adobe logos, product icons,
taglines, product imagery, or trade dress.

Adobe publishes its current trademark and permissions guidance at
[adobe.com/legal/permissions.html](https://www.adobe.com/legal/permissions.html).

## User responsibility

This project is intended for project files you own or have permission to process.
It does not grant any right to use Adobe software, Adobe services, third-party
assets, or project contents that you are not otherwise licensed to use.

Project files and `.uspp` archives can contain copyrighted textures, meshes,
materials, fonts, scripts, or other third-party content. Do not share converted
files unless you have the rights needed to share everything inside them.

This project does not bypass licensing, activation, DRM, encryption, access
controls, subscriptions, or entitlement checks. Do not use it for piracy,
license avoidance, or unauthorized access.

## Copyright and interoperability

Universal SPP is intended only to let independently created software read and
write user-provided project files for compatibility between installed
application versions. The repository should contain independently written code
and interoperability data, not copied vendor source code, copied product
documentation, disassembly listings, decompiled code, leaked material, or
materials obtained under an NDA.

This is not a formal clean-room project. Contributors must still avoid copying
protected expression from Adobe or any other third party. Facts learned from
observing files and application behavior may be documented for interoperability;
copyrighted code, artwork, documentation text, and proprietary assets may not be
copied into this repository.

## Repository contents

This repository is not intended to include Adobe binaries, product icons, logos,
product documentation, sample project files, proprietary materials, or other
Adobe-owned assets. Do not add or distribute those materials here unless you have
explicit permission.

The same rule applies to non-Adobe third-party material. Do not add copyrighted
sample files, fixtures, textures, meshes, fonts, materials, screenshots, or
other assets unless they are original to the contributor or included under a
license that permits redistribution in this repository.

## File conversion risk

Universal SPP modifies copies of project files at the binary level. Conversion
can be lossy and one-way because older application versions cannot represent
every feature written by newer versions. Always keep an untouched backup of the
original project file.
