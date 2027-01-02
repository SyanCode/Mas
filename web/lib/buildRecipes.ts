/** Workflow files shown on the Builds page: each one builds on a tag and publishes a release. */
const head = (labels: string) => `name: Release

on:
  push:
    tags: ["v*"]

permissions:
  contents: write

jobs:
  build:
    runs-on: [${labels}]
    steps:
      - uses: actions/checkout@v5
`;

const release = (files: string) => `      - name: Publish the release
        run: gh release create "$GITHUB_REF_NAME" --generate-notes ${files}
        env:
          GH_TOKEN: \${{ github.token }}
`;

const STEPS: Record<string, { steps: string; files: string }> = {
  node: {
    steps: `      - uses: actions/setup-node@v4
        with:
          node-version: 22
      - run: npm ci
      - run: npm run build
      - run: zip -r app.zip dist
`,
    files: "app.zip",
  },
  android: {
    steps: `      - uses: actions/setup-java@v4
        with:
          distribution: temurin
          java-version: 21
      - uses: android-actions/setup-android@v3
      - run: chmod +x gradlew && ./gradlew assembleRelease
`,
    files: "app/build/outputs/apk/release/*.apk",
  },
  tauri: {
    steps: `      - run: sudo apt-get update && sudo apt-get install -y libwebkit2gtk-4.1-dev libayatana-appindicator3-dev librsvg2-dev
      - uses: dtolnay/rust-toolchain@stable
      - uses: actions/setup-node@v4
        with:
          node-version: 22
      - run: npm ci
      - run: npx tauri build --bundles deb
`,
    files: "src-tauri/target/release/bundle/deb/*.deb",
  },
  go: {
    steps: `      - uses: actions/setup-go@v5
        with:
          go-version-file: go.mod
      - run: CGO_ENABLED=0 GOOS=linux go build -o app-linux .
      - run: CGO_ENABLED=0 GOOS=windows go build -o app.exe .
`,
    files: "app-linux app.exe",
  },
};

export const RECIPES = [["node", "Node.js"], ["android", "Android"], ["tauri", "Tauri (Linux)"], ["go", "Go (Linux + Windows)"]] as const;

export function recipe(kind: string, label: string): string {
  const { steps, files } = STEPS[kind] ?? STEPS.node;
  return head(`self-hosted, ${label}`) + steps + release(files);
}
