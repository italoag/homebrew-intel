class TerminalNotifier < Formula
  desc "Send macOS User Notifications from the command-line"
  homepage "https://github.com/julienXX/terminal-notifier"
  url "https://github.com/julienXX/terminal-notifier/archive/refs/tags/3.1.0.tar.gz"
  sha256 "7dac44a563f00c10d49aa2da4cde9d1fecdb12b36ed57fe7fdff789c3578421e"
  license "MIT"
  compatibility_version 1
  head "https://github.com/julienXX/terminal-notifier.git", branch: "master"


  depends_on xcode: :build
  depends_on :macos

  deny_network_access!

  def install
    xcodebuild "-arch", Hardware::CPU.arch,
               "-project", "Terminal Notifier.xcodeproj",
               "-target", "terminal-notifier",
               "SYMROOT=build",
               "-verbose",
               "MACOSX_DEPLOYMENT_TARGET=#{MacOS.version}"
    prefix.install "build/Release/terminal-notifier.app"
    bin.write_exec_script prefix/"terminal-notifier.app/Contents/MacOS/terminal-notifier"
  end

  test do
    # Running the binary initialises NSApplication, which aborts without a window server
    app = prefix/"terminal-notifier.app"
    plist = app/"Contents/Info.plist"
    assert_match version.to_s, shell_output("/usr/bin/plutil -extract CFBundleShortVersionString raw #{plist}")

    # check the signature and not just the version.
    system "/usr/bin/codesign", "--verify", "--strict", app
    assert_match "fr.julienxx.oss.terminal-notifier",
                 shell_output("/usr/bin/codesign -dv #{app} 2>&1")
  end
  bottle do
    root_url "https://github.com/italoag/homebrew-intel/releases/download/tahoe-bottles"
    sha256 cellar: :any_skip_relocation, tahoe: "7b18c53fae7ec80e4847b281517b79eb4360ef07d71ee546cb351d9374f517c4"
  end

end
