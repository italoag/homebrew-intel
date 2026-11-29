class Localai < Formula
  desc "OpenAI alternative"
  homepage "https://localai.io"
  url "https://github.com/mudler/LocalAI/releases/download/v5.1.0/LocalAI-v5.1.0-source.tar.gz"
  sha256 "fa42340a76dc1cbbfdacf2779f21c7b4858221237a7a94e9fe695ec6f9166164"
  license "MIT"
  head "https://github.com/mudler/LocalAI.git", branch: "master"


  depends_on "italoag/intel/go" => :build
  depends_on "italoag/intel/node" => :build
  depends_on "italoag/intel/protobuf" => :build
  depends_on "italoag/intel/protoc-gen-go" => :build
  depends_on "italoag/intel/protoc-gen-go-grpc" => :build

  def install
    ENV["SDKROOT"] = MacOS.sdk_path if OS.mac?

    system "make", "build", "VERSION=#{version}"
    bin.install "local-ai"
  end

  test do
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
    sha256 cellar: :any_skip_relocation, tahoe: "06aaca533b4de91f0ed3d1e32857ad6371080892092b4678e7b64fff03ab805d"
  end

end
