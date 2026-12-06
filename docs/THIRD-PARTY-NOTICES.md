# Third-party notices — private review

This inventory records identified components, not a final legal opinion or complete software bill of materials. Preserve original copyright headers and license texts.

| Component | Identified license / notice | Location |
|---|---|---|
| URFD-NG | GPL version 3 or later per source headers | source/LICENSE, source/reflector/ |
| TCD-NG | GPLv3 text; consult individual file headers | source/tcd/LICENSE |
| Codec2 | LGPL version 2.1 per codec2.cpp header | source/tcd/codec2/, licenses/LGPL-2.1.txt |
| Kiss FFT | BSD 3-clause notice, Mark Borgerding | source/tcd/codec2/kiss_fft.cpp |
| IMBE vocoder | GPL version 3 or later per upstream component README | source/tcd/imbe/README.md and file headers |
| Saira | SIL OFL 1.1 notice retained; font binary not included | source/dashboard/fonts/SAIRA-OFL.txt |

Upstream baseline recorded by the project: `aa556acfe7cfa51705761d8f24e14a3d52ca16ac`, [jcmerg/urfd-ng](https://github.com/jcmerg/urfd-ng). Exact provenance and modifications must be reconciled against that upstream revision before redistribution. Do not remove original notices or imply upstream endorsement.

The native review installer builds reflector source on the recipient's Ubuntu host; it does not ship precompiled reflector or transcoder binaries. The reflector uses distribution-provided curl, Opus, OpenSSL, libwebsockets and nlohmann-json; the TCD build additionally uses SpeexDSP and ncurses. OpenDHT and SQL credential backends are disabled for the native review reflector. Review exact dependency versions, license compatibility and applicable exceptions before distributing any binary. Review LGPL requirements for modified library source and relinking before distributing a combined TCD binary. The source archive must include applicable license texts, corresponding source and build scripts, and prominent notices of modifications and dates. Do not impose restrictions inconsistent with recipients' license rights, even for private beta copies.

Outstanding: full file-level license inventory, upstream provenance comparison, dependency license compatibility and patent considerations where applicable, and release packaging verification. This document does not certify compliance.
