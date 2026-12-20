class Localai < Formula
  desc "OpenAI alternative"
  homepage "https://localai.io"
  url "https://github.com/mudler/LocalAI/releases/download/v5.3.0/LocalAI-v5.3.0-source.tar.gz"
  sha256 "37cd9083eb18126773ded62830f90704b37612f98498db16f7648b808f781f16"
  license "MIT"
  revision 1
  head "https://github.com/mudler/LocalAI.git", branch: "master"


  depends_on "italoag/intel/go" => :build
  depends_on "italoag/intel/node" => :build
  depends_on "italoag/intel/protobuf" => :build
  depends_on "italoag/intel/protoc-gen-go" => :build
  depends_on "italoag/intel/protoc-gen-go-grpc" => :build

  def install
    ENV["SDKROOT"] = MacOS.sdk_path if OS.mac?

    # Upstream only treats a `v`-prefixed version as a tagged release
    system "make", "build", "VERSION=v#{version}"
    bin.install "local-ai"
  end

  test do
    assert_match "v#{version}", shell_output("#{bin}/local-ai --version")

    addr = "127.0.0.1:#{free_port}"

    # The add-on owner opens `/` at startup, which the Linux test sandbox denies
    with_test_process(bin/"local-ai", "run", "--address", addr, "--addons-enabled=false") do
      sleep 5

      response = shell_output("curl -s -i #{addr}/readyz")
      assert_match "HTTP/1.1 200 OK", response
    end
  end
  bottle do
    root_url "https://github.com/italoag/homebrew-intel/releases/download/tahoe-bottles"
    sha256 cellar: :any_skip_relocation, tahoe: "896f6837f652c4b6739818b6c50d6a4a12a876e73ff8421d4bec79a57ff4d45c"
  end

end
