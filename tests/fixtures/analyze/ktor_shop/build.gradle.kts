plugins {
    kotlin("jvm") version "2.3.21"
}

group = "com.shop"
version = "0.0.1-SNAPSHOT"

repositories {
    mavenCentral()
}

dependencies {
    implementation("io.ktor:ktor-server-core:3.6.2")
    implementation("io.ktor:ktor-server-netty:3.6.2")
    implementation("io.ktor:ktor-server-auth:3.6.2")
    implementation("io.ktor:ktor-server-routing-openapi:3.6.2")
    implementation("io.ktor:ktor-client-cio:3.6.2")
    implementation("org.jetbrains.exposed:exposed-core:0.55.0")
    implementation("org.jetbrains.exposed:exposed-jdbc:0.55.0")
    testImplementation("io.ktor:ktor-server-test-host:3.6.2")
}

kotlin {
    jvmToolchain(21)
}
