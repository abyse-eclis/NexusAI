# Third-party notices

NexusAI depends on FastAPI, Pydantic Settings, HTTPX, psutil, Uvicorn, and optionally `nvidia-ml-py` on the backend. The dashboard uses Next.js, React, TypeScript, and Lucide React. Backend and dashboard integration checks also use the official OpenAI Python and TypeScript SDKs.

The dashboard bundles local font assets from Inter, Noto Sans Thai, and JetBrains Mono. Each is distributed under the SIL Open Font License 1.1 (OFL-1.1). The package copies of the license texts are included with the installed font distributions; upstream license sources are [Inter](https://github.com/rsms/inter/blob/master/LICENSE.txt), [Noto Sans Thai](https://github.com/google/fonts/blob/main/ofl/notosansthai/OFL.txt), and [JetBrains Mono](https://github.com/JetBrains/JetBrainsMono/blob/master/OFL.txt). Font copyrights remain with their respective authors.

The dashboard also includes built MIT-licensed RakUI packages in `vendor/rakui/` because these package names were not available on the public npm registry at integration time. Each archive includes its package license and is attributed to RakUI commit `7abbf0247e820aed49920f37ed607ac37eb7e5d5`; see [docs/RAKUI_INTEGRATION.md](docs/RAKUI_INTEGRATION.md) for package versions, usage, and limitations. Preserve the included RakUI copyright and MIT license notices when redistributing.

Third-party dependency licenses are separate from the AGPL-3.0 license for NexusAI source code. Consult installed package metadata and upstream license files before redistributing a bundled build.

Models served through Ollama retain their own model licenses and acceptable-use terms. NexusAI does not grant rights to model weights or outputs.
