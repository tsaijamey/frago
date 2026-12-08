# Homebrew Cask template for Frago Desktop
# Note: Official Homebrew Cask submission requires Apple Developer ID signing + notarization.
# Replace VERSION and SHA256 placeholders with release-desktop.yml artifacts before publishing.
cask "frago" do
  arch arm: "aarch64", intel: "x64"

  version "1.5.146"
  sha256 arm:   "REPLACE_WITH_MACOS_AARCH64_DMG_SHA256",
         intel: "REPLACE_WITH_MACOS_X64_DMG_SHA256"

  url "https://github.com/frago-ai/frago/releases/download/desktop-v#{version}/Frago_#{version}_#{arch}.dmg",
      verified: "github.com/frago-ai/frago/"
  name "Frago"
  desc "Cross-platform desktop cockpit and background launcher for Frago"
  homepage "https://github.com/frago-ai/frago"

  depends_on macos: ">= :monterey"

  app "Frago.app"

  zap trash: [
    "~/Library/Application Support/ai.frago.desktop",
    "~/Library/Caches/ai.frago.desktop",
    "~/Library/Preferences/ai.frago.desktop.plist",
    "~/Library/Saved Application State/ai.frago.desktop.savedState",
  ]
end
