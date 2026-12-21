name := """play-shop"""

version := "1.0-SNAPSHOT"

lazy val root = (project in file(".")).enablePlugins(PlayScala)

scalaVersion := "2.13.14"

libraryDependencies ++= Seq(
  guice,
  "org.playframework.anorm" %% "anorm" % "2.7.0",
  "com.stripe" % "stripe-java" % "24.16.0"
)
