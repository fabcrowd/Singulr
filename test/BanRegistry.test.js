const { expect } = require("chai");
const { ethers } = require("hardhat");

describe("BanRegistry", function () {
  const fingerprint = ethers.id("test-fingerprint");

  async function deployRegistry() {
    const BanRegistry = await ethers.getContractFactory("BanRegistry");
    return BanRegistry.deploy();
  }

  it("registers a fingerprint", async function () {
    const registry = await deployRegistry();
    await registry.registerFingerprint(fingerprint, 42);
    const record = await registry.fingerprints(fingerprint);
    expect(record.registered).to.equal(true);
    expect(record.registrantChannel).to.equal(42n);
  });

  it("records ban and isBanned reflects active count", async function () {
    const registry = await deployRegistry();
    await registry.recordBan(fingerprint, 2, 3, 99); // SCAM_FRAUD, PERMANENT
    expect(await registry.isBanned(fingerprint)).to.equal(true);
    expect(await registry.activeBanCount(fingerprint)).to.equal(1n);
  });

  it("getReputation returns score and active ban count", async function () {
    const registry = await deployRegistry();
    await registry.recordBan(fingerprint, 2, 3, 99);
    const [score, activeBans] = await registry.getReputation(fingerprint);
    expect(activeBans).to.equal(1n);
    expect(score).to.be.gt(0n);
  });

  it("overturnBan deactivates a ban", async function () {
    const registry = await deployRegistry();
    await registry.recordBan(fingerprint, 9, 0, 1); // OTHER, LOW
    await registry.overturnBan(fingerprint, 0);
    expect(await registry.isBanned(fingerprint)).to.equal(false);
    const ban = await registry.getBanRecord(fingerprint, 0);
    expect(ban.status).to.equal(1n); // OVERTURNED
  });

  it("weighs ban evasion as heavily as scam/fraud", async function () {
    const registry = await deployRegistry();
    const evader = ethers.id("evader-fingerprint");
    const spammer = ethers.id("spammer-fingerprint");
    await registry.recordBan(evader, 8, 2, 1); // BAN_EVASION, HIGH
    await registry.recordBan(spammer, 0, 2, 1); // SPAM, HIGH
    const [evaderScore] = await registry.getReputation(evader);
    const [spamScore] = await registry.getReputation(spammer);
    expect(evaderScore).to.equal(100n); // 50 severity + 50 category
    expect(evaderScore).to.be.gt(spamScore);
  });

  it("rejects non-registrar recordBan", async function () {
    const registry = await deployRegistry();
    const [, stranger] = await ethers.getSigners();
    await expect(
      registry.connect(stranger).recordBan(fingerprint, 9, 0, 1)
    ).to.be.revertedWith("not registrar");
  });
});
